"""Experiment service against Postgres: lifecycle, audit, assignment and results counts."""

import itertools
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.experiments import Variant, assign_variant
from app.errors import AppError, NotFound
from app.repositories import analytics as repo
from app.services import experiments as service
from tests.factories import make_user
from tests.factories.analytics import make_assignment, make_event, make_experiment

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
AB = [{"key": "control", "weight": 50}, {"key": "treatment", "weight": 50}]


def audit_actions(db: Session, experiment_id: int) -> list[str]:
    return list(
        db.execute(
            text("SELECT action FROM audit_log WHERE entity_type = 'experiment' AND entity_id = :id ORDER BY id"),
            {"id": experiment_id},
        ).scalars()
    )


def test_create_validates_and_audits(db: Session) -> None:
    admin = make_user(db, role="admin")
    x = service.create(db, key="homepage", description="hero copy", variants=AB, actor_id=admin)
    assert (x.key, x.status, x.variants) == ("homepage", "draft", AB)
    assert audit_actions(db, x.id) == ["experiment.create"]
    with pytest.raises(AppError) as dup:
        service.create(db, key="homepage", description="", variants=AB, actor_id=admin)
    assert (dup.value.code, dup.value.status) == ("experiment_key_taken", 409)
    with pytest.raises(AppError) as bad:
        service.create(db, key="other", description="", variants=[AB[0], AB[0]], actor_id=admin)
    assert bad.value.code == "duplicate_variant_key"


def test_lifecycle_and_audit(db: Session) -> None:
    x = service.create(db, key="flow", description="", variants=AB, actor_id=None)
    started = service.transition(db, x.id, "start", actor_id=None, now=NOW)
    assert (started.status, started.started_at, started.stopped_at) == ("running", NOW, None)
    with pytest.raises(AppError) as again:
        service.transition(db, x.id, "start", actor_id=None, now=NOW)
    assert (again.value.code, again.value.status) == ("invalid_experiment_transition", 409)
    stopped = service.transition(db, x.id, "stop", actor_id=None, now=NOW + timedelta(days=1))
    assert (stopped.status, stopped.started_at, stopped.stopped_at) == ("stopped", NOW, NOW + timedelta(days=1))
    assert audit_actions(db, x.id) == ["experiment.create", "experiment.start", "experiment.stop"]
    with pytest.raises(NotFound):
        service.transition(db, 999_999, "start", actor_id=None, now=NOW)


def test_update_variants_only_in_draft(db: Session) -> None:
    x = service.create(db, key="edit", description="", variants=AB, actor_id=None)
    changed = service.update(db, x.id, description="new", variants=[*AB, {"key": "c", "weight": 10}], actor_id=None)
    assert changed.description == "new" and len(changed.variants) == 3
    service.transition(db, x.id, "start", actor_id=None, now=NOW)
    assert service.update(db, x.id, description="still ok", variants=None, actor_id=None).description == "still ok"
    with pytest.raises(AppError) as err:
        service.update(db, x.id, description=None, variants=AB, actor_id=None)
    assert err.value.code == "experiment_not_draft"
    assert audit_actions(db, x.id).count("experiment.update") == 2


def test_delete_only_drafts(db: Session) -> None:
    x = service.create(db, key="gone", description="", variants=AB, actor_id=None)
    service.delete(db, x.id, actor_id=None)
    assert repo.get_experiment(db, x.id) is None
    assert audit_actions(db, x.id)[-1] == "experiment.delete"
    y = service.create(db, key="kept", description="", variants=AB, actor_id=None)
    service.transition(db, y.id, "start", actor_id=None, now=NOW)
    with pytest.raises(AppError):
        service.delete(db, y.id, actor_id=None)


def test_list_paginates_newest_first(db: Session) -> None:
    ids = [service.create(db, key=f"k{i}", description="", variants=AB, actor_id=None).id for i in range(5)]
    page, next_id = service.list_page(db, status=None, after_id=None, limit=2)
    assert [x.id for x in page] == ids[::-1][:2]
    page2, next2 = service.list_page(db, status=None, after_id=next_id, limit=2)
    assert [x.id for x in page2] == ids[::-1][2:4]
    page3, next3 = service.list_page(db, status=None, after_id=next2, limit=2)
    assert [x.id for x in page3] == [ids[0]] and next3 is None
    service.transition(db, ids[1], "start", actor_id=None, now=NOW)
    running, _ = service.list_page(db, status="running", after_id=None, limit=10)
    assert [x.id for x in running] == [ids[1]]


def test_pricing_page_preset_is_idempotent(db: Session) -> None:
    x, created = service.ensure_pricing_page(db, actor_id=None)
    assert created and x.key == "pricing_page" and x.status == "draft"
    assert x.variants == [{"key": "control", "weight": 50}, {"key": "annual_first", "weight": 50}]
    y, created_again = service.ensure_pricing_page(db, actor_id=None)
    assert not created_again and y.id == x.id


def test_seed_pricing_page_creates_and_starts_once(db: Session) -> None:
    x, created, started = service.seed_pricing_page(db, actor_id=None, now=NOW)
    assert (created, started, x.key, x.status, x.started_at) == (True, True, "pricing_page", "running", NOW)
    assert x.variants == [{"key": "control", "weight": 50}, {"key": "annual_first", "weight": 50}]
    y, created_again, started_again = service.seed_pricing_page(db, actor_id=None, now=NOW + timedelta(days=1))
    assert (created_again, started_again, y.id, y.status, y.started_at) == (False, False, x.id, "running", NOW)
    assert audit_actions(db, x.id) == ["experiment.create", "experiment.start"]


def test_seed_pricing_page_starts_an_existing_draft_without_touching_it(db: Session) -> None:
    uid = make_user(db, role="admin")
    draft, _ = service.ensure_pricing_page(db, actor_id=uid)
    service.update(db, draft.id, description="edited by an admin", variants=None, actor_id=uid)
    x, created, started = service.seed_pricing_page(db, actor_id=uid, now=NOW)
    assert (x.id, created, started, x.status, x.description) == (draft.id, False, True, "running", "edited by an admin")
    assert audit_actions(db, x.id) == ["experiment.create", "experiment.update", "experiment.start"]
    actor = db.execute(
        text("SELECT actor_id FROM audit_log WHERE action = 'experiment.start' AND entity_id = :id"), {"id": x.id}
    ).scalar_one()
    assert actor == uid


def test_seed_pricing_page_leaves_a_stopped_experiment_stopped(db: Session) -> None:
    x, _, _ = service.seed_pricing_page(db, actor_id=None, now=NOW)
    service.transition(db, x.id, "stop", actor_id=None, now=NOW + timedelta(days=7))
    y, created, started = service.seed_pricing_page(db, actor_id=None, now=NOW + timedelta(days=8))
    assert (y.id, created, started, y.status) == (x.id, False, False, "stopped")
    assert audit_actions(db, x.id) == ["experiment.create", "experiment.start", "experiment.stop"]


def test_seeded_pricing_page_assigns_and_records(db: Session) -> None:
    service.seed_pricing_page(db, actor_id=None, now=NOW)
    result = service.assign(db, key="pricing_page", visitor_id="visitor-seed-0000000000", user_id=None, now=NOW)
    assert result.recorded and result.variant in {"control", "annual_first"}


def test_assign_running_records_once_and_matches_hash(db: Session) -> None:
    uid = make_user(db)
    x = service.create(db, key="assign", description="", variants=AB, actor_id=None)
    service.transition(db, x.id, "start", actor_id=None, now=NOW)
    vid = "visitor-bbbbbbbbbbbbbbbb"
    first = service.assign(db, key="assign", visitor_id=vid, user_id=uid, now=NOW)
    second = service.assign(db, key="assign", visitor_id=vid, user_id=None, now=NOW + timedelta(hours=1))
    expected = assign_variant("assign", vid, [Variant("control", 50), Variant("treatment", 50)])
    assert first.variant == second.variant == expected
    assert first.recorded and second.recorded
    row = db.execute(text("SELECT user_id, assigned_at, variant FROM experiment_assignments")).one()
    assert (row.user_id, row.assigned_at, row.variant) == (uid, NOW, expected)


def test_assign_keeps_the_stored_variant(db: Session) -> None:
    # If the stored row disagrees with the hash (e.g. weights were edited in an earlier draft),
    # the visitor keeps what they were first shown.
    exp = make_experiment(db, key="sticky", variants=AB, status="running", started_at=NOW)
    vid = "visitor-cccccccccccccccc"
    hashed = assign_variant("sticky", vid, [Variant("control", 50), Variant("treatment", 50)])
    other = "treatment" if hashed == "control" else "control"
    make_assignment(db, exp, vid, other, at=NOW)
    assert service.assign(db, key="sticky", visitor_id=vid, user_id=None, now=NOW).variant == other


def test_assign_refused_budget_returns_hash_variant_unrecorded(db: Session) -> None:
    make_experiment(db, key="budget", variants=AB, status="running", started_at=NOW)
    vid = "visitor-eeeeeeeeeeeeeeee"
    result = service.assign(db, key="budget", visitor_id=vid, user_id=None, now=NOW, allow_new_exposure=lambda: False)
    expected = assign_variant("budget", vid, [Variant("control", 50), Variant("treatment", 50)])
    assert (result.variant, result.recorded, result.throttled) == (expected, False, True)
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 0


def test_assign_asks_the_budget_only_for_new_exposures(db: Session) -> None:
    make_experiment(db, key="budget", variants=AB, status="running", started_at=NOW)
    make_experiment(db, key="idle_budget", variants=AB)
    calls: list[str] = []

    def allow() -> bool:
        calls.append("asked")
        return True

    vid = "visitor-ffffffffffffffff"
    for _ in range(3):
        assert service.assign(
            db, key="budget", visitor_id=vid, user_id=None, now=NOW, allow_new_exposure=allow
        ).recorded
    service.assign(db, key="idle_budget", visitor_id=vid, user_id=None, now=NOW, allow_new_exposure=allow)
    assert calls == ["asked"]


def test_assign_known_visitor_is_recorded_even_when_budget_is_spent(db: Session) -> None:
    make_experiment(db, key="budget", variants=AB, status="running", started_at=NOW)
    vid = "visitor-gggggggggggggggg"
    first = service.assign(db, key="budget", visitor_id=vid, user_id=None, now=NOW)
    again = service.assign(db, key="budget", visitor_id=vid, user_id=None, now=NOW, allow_new_exposure=lambda: False)
    assert (again.variant, again.recorded, again.throttled) == (first.variant, True, False)


@pytest.mark.parametrize("status", ["draft", "stopped"])
def test_assign_not_running_returns_control_without_recording(db: Session, status: str) -> None:
    make_experiment(
        db,
        key="idle",
        variants=[{"key": "base", "weight": 1}, {"key": "new", "weight": 99}],
        status=status,
        started_at=NOW if status == "stopped" else None,
        stopped_at=NOW if status == "stopped" else None,
    )
    for i in range(20):
        result = service.assign(db, key="idle", visitor_id=f"visitor-{i:020d}", user_id=None, now=NOW)
        assert (result.variant, result.recorded) == ("base", False)
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 0


def test_assign_unknown_experiment(db: Session) -> None:
    with pytest.raises(NotFound):
        service.assign(db, key="nope", visitor_id="visitor-dddddddddddddddd", user_id=None, now=NOW)


_order_ids = itertools.count(1)


def _paid(db: Session, visitor: str, cents: int, at: datetime, user_id: int | None = None) -> None:
    props: dict[str, Any] = {"order_id": next(_order_ids), "total_cents": cents}
    make_event(db, visitor, "order_paid", at=at, user_id=user_id, properties=props)


def test_results_against_hand_computed_example(db: Session) -> None:
    """
    control (4 visitors):  c1 bought 2000 + 1000 after assignment (one conversion, 3000)
                           c2 bought 500 BEFORE assignment (not a conversion)
                           c3, c4 nothing
                           -> 1/4 = 25%, revenue 3000, 750 per visitor
    treatment (4 visitors): t1 bought 4000 as a linked user on another visitor id (counts)
                           t2 bought 1000 (counts), t3 bought 999 after the stop (doesn't)
                           t4 nothing
                           -> 2/4 = 50%, revenue 5000, 1250 per visitor
    unused variant "c": 0 visitors.
    """
    buyer = make_user(db)
    stop = NOW + timedelta(days=7)
    exp = make_experiment(
        db,
        key="hand",
        variants=[*AB, {"key": "c", "weight": 1}],
        status="stopped",
        started_at=NOW,
        stopped_at=stop,
    )
    t0 = NOW + timedelta(hours=1)
    for v in ("c1", "c2", "c3", "c4"):
        make_assignment(db, exp, v, "control", at=t0)
    make_assignment(db, exp, "t1", "treatment", at=t0, user_id=buyer)
    for v in ("t2", "t3", "t4"):
        make_assignment(db, exp, v, "treatment", at=t0)

    _paid(db, "c1", 2000, t0 + timedelta(hours=1))
    _paid(db, "c1", 1000, t0 + timedelta(hours=2))
    _paid(db, "c2", 500, t0 - timedelta(minutes=1))
    _paid(db, "t1-phone", 4000, t0 + timedelta(days=1), user_id=buyer)
    _paid(db, "t2", 1000, t0 + timedelta(days=2))
    _paid(db, "t3", 999, stop + timedelta(seconds=1))

    experiment, stats = service.results(db, exp)
    by = {s.key: s for s in stats}
    assert [s.key for s in stats] == ["control", "treatment", "c"]
    control, treatment, unused = by["control"], by["treatment"], by["c"]
    assert (control.visitors, control.conversions, control.revenue_cents) == (4, 1, 3000)
    assert (control.conversion_rate, control.revenue_per_visitor_cents) == (0.25, 750)
    assert control.is_control and control.comparison is None
    assert (treatment.visitors, treatment.conversions, treatment.revenue_cents) == (4, 2, 5000)
    assert (treatment.conversion_rate, treatment.revenue_per_visitor_cents) == (0.5, 1250)
    # Pooled p = 3/8; SE = sqrt(3/8 * 5/8 * (1/4 + 1/4)) = 0.342327; z = 0.25 / 0.342327 = 0.730297
    # p = erfc(0.730297 / sqrt 2) = 0.465209. Unpooled SE = sqrt(.25*.75/4 + .5*.5/4) = 0.330719
    cmp = treatment.comparison
    assert cmp is not None
    assert cmp.diff == pytest.approx(0.25)
    assert cmp.z == pytest.approx(0.730297, abs=1e-6)
    assert cmp.p_value == pytest.approx(0.465209, abs=1e-6)
    assert cmp.ci_low == pytest.approx(0.25 - 1.959964 * 0.330719, abs=1e-5)
    assert cmp.ci_high == pytest.approx(0.25 + 1.959964 * 0.330719, abs=1e-5)
    assert not cmp.significant
    assert "fewer than 100 visitors" in treatment.warnings
    assert (unused.visitors, unused.conversions, unused.revenue_per_visitor_cents) == (0, 0, 0)
    assert unused.comparison is None  # empty group: test undefined
    assert experiment.key == "hand"


def test_results_count_a_visitor_once_even_matching_by_visitor_and_user(db: Session) -> None:
    buyer = make_user(db)
    exp = make_experiment(db, key="once", status="running", started_at=NOW)
    make_assignment(db, exp, "v1", "control", at=NOW, user_id=buyer)
    _paid(db, "v1", 700, NOW + timedelta(hours=1), user_id=buyer)  # matches both ways
    _, stats = service.results(db, exp)
    assert (stats[0].visitors, stats[0].conversions, stats[0].revenue_cents) == (1, 1, 700)


def test_results_credit_one_order_to_one_exposure_across_devices(db: Session) -> None:
    """One user, logged in on a laptop (control) and a phone (treatment), pays one order from
    the phone. Both exposures match the order through user_id; it must count once, in the
    phone's variant (exact visitor match wins), not as a conversion in both arms."""
    buyer = make_user(db)
    exp = make_experiment(db, key="devices", status="running", started_at=NOW)
    make_assignment(db, exp, "laptop", "control", at=NOW, user_id=buyer)
    make_assignment(db, exp, "phone", "treatment", at=NOW + timedelta(minutes=1), user_id=buyer)
    _paid(db, "phone", 5000, NOW + timedelta(hours=1), user_id=buyer)

    _, stats = service.results(db, exp)
    by = {s.key: s for s in stats}
    assert (by["control"].visitors, by["control"].conversions, by["control"].revenue_cents) == (1, 0, 0)
    assert (by["treatment"].visitors, by["treatment"].conversions, by["treatment"].revenue_cents) == (1, 1, 5000)
    assert sum(s.conversions for s in stats) == 1


def test_results_credit_order_from_unexposed_device_to_earliest_exposure(db: Session) -> None:
    """The order comes from a third device that was never exposed: it goes to the user's
    earliest eligible exposure, once."""
    buyer = make_user(db)
    exp = make_experiment(db, key="devices2", status="running", started_at=NOW)
    make_assignment(db, exp, "laptop", "control", at=NOW + timedelta(minutes=5), user_id=buyer)
    make_assignment(db, exp, "phone", "treatment", at=NOW, user_id=buyer)
    _paid(db, "tablet", 1200, NOW + timedelta(hours=1), user_id=buyer)

    _, stats = service.results(db, exp)
    by = {s.key: s for s in stats}
    assert (by["treatment"].conversions, by["treatment"].revenue_cents) == (1, 1200)
    assert (by["control"].conversions, by["control"].revenue_cents) == (0, 0)
