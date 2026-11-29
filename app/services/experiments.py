"""Experiments: admin lifecycle, visitor assignment and results.

Counting happens in SQL (repositories.analytics.experiment_counts); the statistics happen
here and in app.domain.experiments, in plain Python, so they can be unit tested against
hand-computed numbers."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.domain import experiments as domain
from app.errors import AppError, Conflict, NotFound
from app.repositories import analytics as repo
from app.repositories.analytics import ExperimentRow

log = structlog.get_logger()

CURRENCY = "USD"
METHOD = (
    "Conversion = an exposed visitor with an order_paid event at or after assignment and before the experiment "
    "stopped. Each variant is compared with the control by a two-sided two-proportion z-test (pooled standard "
    "error) and a 95% Wald interval for the difference (unpooled). The visitor split is checked against the "
    "weights (chi-square, sample ratio mismatch below p = 0.001 is flagged). Not corrected for peeking or "
    "multiple variants; see docs/decisions/0002-experiment-stats.md."
)


def _invalid(exc: domain.ExperimentError) -> AppError:
    return AppError(exc.code, exc.message, field="variants")


def _variants_json(variants: list[domain.Variant]) -> list[dict[str, Any]]:
    return [{"key": v.key, "weight": v.weight} for v in variants]


def _snapshot(x: ExperimentRow) -> dict[str, Any]:
    return {"key": x.key, "description": x.description, "variants": x.variants, "status": x.status}


def _get(session: Session, experiment_id: int, *, for_update: bool = False) -> ExperimentRow:
    found = repo.get_experiment(session, experiment_id, for_update=for_update)
    if found is None:
        raise NotFound("experiment")
    return found


# ---------- Admin ----------


def create(
    session: Session, *, key: str, description: str, variants: list[dict[str, Any]], actor_id: int | None
) -> ExperimentRow:
    try:
        parsed = domain.parse_variants(variants)
    except domain.ExperimentError as exc:
        raise _invalid(exc) from exc
    created = repo.insert_experiment(session, key=key, description=description, variants=_variants_json(parsed))
    if created is None:
        raise Conflict("experiment_key_taken", f"An experiment with key '{key}' already exists", field="key")
    audit.record(
        session,
        action="experiment.create",
        entity_type="experiment",
        entity_id=created.id,
        actor_id=actor_id,
        after=_snapshot(created),
    )
    session.commit()
    return created


def get(session: Session, experiment_id: int) -> ExperimentRow:
    return _get(session, experiment_id)


def list_page(
    session: Session, *, status: str | None, after_id: int | None, limit: int
) -> tuple[list[ExperimentRow], int | None]:
    """A page plus the id to continue after (None on the last page)."""
    rows = repo.list_experiments(session, status=status, after_id=after_id, limit=limit + 1)
    if len(rows) > limit:
        return rows[:limit], rows[limit - 1].id
    return rows, None


def update(
    session: Session,
    experiment_id: int,
    *,
    description: str | None,
    variants: list[dict[str, Any]] | None,
    actor_id: int | None,
) -> ExperimentRow:
    current = _get(session, experiment_id, for_update=True)
    new_variants = current.variants
    if variants is not None:
        if not domain.can_edit_variants(current.status):
            raise Conflict(
                "experiment_not_draft", "Variants can only change while the experiment is a draft", field="variants"
            )
        try:
            new_variants = _variants_json(domain.parse_variants(variants))
        except domain.ExperimentError as exc:
            raise _invalid(exc) from exc
    updated = repo.update_experiment(
        session,
        experiment_id,
        description=current.description if description is None else description,
        variants=new_variants,
    )
    audit.record(
        session,
        action="experiment.update",
        entity_type="experiment",
        entity_id=experiment_id,
        actor_id=actor_id,
        before=_snapshot(current),
        after=_snapshot(updated),
    )
    session.commit()
    return updated


def delete(session: Session, experiment_id: int, *, actor_id: int | None) -> None:
    """Only drafts: a started experiment has exposure data that results depend on."""
    current = _get(session, experiment_id, for_update=True)
    if current.status != "draft":
        raise Conflict("experiment_not_draft", "Only draft experiments can be deleted; stop it instead")
    repo.delete_experiment(session, experiment_id)
    audit.record(
        session,
        action="experiment.delete",
        entity_type="experiment",
        entity_id=experiment_id,
        actor_id=actor_id,
        before=_snapshot(current),
    )
    session.commit()


def transition(
    session: Session, experiment_id: int, action: domain.Action, *, actor_id: int | None, now: datetime
) -> ExperimentRow:
    """start / stop. The row lock serializes two admins pressing the button at once; the second
    sees the new status and gets a 409 from the state machine."""
    current = _get(session, experiment_id, for_update=True)
    try:
        new_status = domain.next_status(current.status, action)
    except domain.ExperimentError as exc:
        raise Conflict(exc.code, exc.message) from exc
    updated = repo.set_experiment_status(session, experiment_id, status=new_status, at=now)
    audit.record(
        session,
        action=f"experiment.{action}",
        entity_type="experiment",
        entity_id=experiment_id,
        actor_id=actor_id,
        before={"status": current.status},
        after={"status": updated.status},
    )
    session.commit()
    return updated


def ensure_pricing_page(session: Session, *, actor_id: int | None) -> tuple[ExperimentRow, bool]:
    """Create the "pricing_page" experiment the frontend uses (control / annual_first, 50/50) as
    a draft, if it doesn't exist. Idempotent: returns (experiment, created). An admin still has
    to start it, so seeding never changes what live visitors see."""
    existing = repo.get_experiment_by_key(session, domain.PRICING_PAGE_KEY)
    if existing is not None:
        return existing, False
    created = repo.insert_experiment(
        session,
        key=domain.PRICING_PAGE_KEY,
        description=domain.PRICING_PAGE_DESCRIPTION,
        variants=_variants_json(list(domain.PRICING_PAGE_VARIANTS)),
    )
    if created is None:  # another admin created it between our read and insert
        winner = repo.get_experiment_by_key(session, domain.PRICING_PAGE_KEY)
        assert winner is not None
        return winner, False
    audit.record(
        session,
        action="experiment.create",
        entity_type="experiment",
        entity_id=created.id,
        actor_id=actor_id,
        after=_snapshot(created),
    )
    session.commit()
    return created, True


def seed_pricing_page(session: Session, *, actor_id: int | None, now: datetime) -> tuple[ExperimentRow, bool, bool]:
    """Make sure the "pricing_page" experiment (control / annual_first, 50/50) exists and is
    running, for the deployed demo. Idempotent: returns (experiment, created, started).

    - missing: created and started (two audit rows, experiment.create and experiment.start);
    - draft: started;
    - running: nothing changes;
    - stopped: left stopped. A stopped experiment can't restart (its results are frozen), and
      seeding must never undo an admin's decision; create a new experiment instead.
    An existing experiment's description and variants are never overwritten either.

    Concurrent calls: the INSERT ... ON CONFLICT lets one create it (the other waits for that
    commit and inserts nothing), and the row lock serializes the start, so the second caller
    sees it running and changes nothing."""
    created_row = repo.insert_experiment(
        session,
        key=domain.PRICING_PAGE_KEY,
        description=domain.PRICING_PAGE_DESCRIPTION,
        variants=_variants_json(list(domain.PRICING_PAGE_VARIANTS)),
    )
    if created_row is not None:
        audit.record(
            session,
            action="experiment.create",
            entity_type="experiment",
            entity_id=created_row.id,
            actor_id=actor_id,
            after=_snapshot(created_row),
        )
        experiment_id = created_row.id
    else:
        existing = repo.get_experiment_by_key(session, domain.PRICING_PAGE_KEY)
        assert existing is not None  # the conflicting row is committed and visible to this statement
        experiment_id = existing.id
    current = _get(session, experiment_id, for_update=True)
    started = False
    if current.status == "draft":
        current = repo.set_experiment_status(
            session, experiment_id, status=domain.next_status(current.status, "start"), at=now
        )
        audit.record(
            session,
            action="experiment.start",
            entity_type="experiment",
            entity_id=experiment_id,
            actor_id=actor_id,
            before={"status": "draft"},
            after={"status": current.status},
        )
        started = True
    session.commit()
    return current, created_row is not None, started


# ---------- Visitors ----------


@dataclass(frozen=True)
class AssignmentResult:
    experiment_key: str
    variant: str
    recorded: bool
    throttled: bool = False  # a new exposure was refused by the caller's budget (see assign)


def assign(
    session: Session,
    *,
    key: str,
    visitor_id: str,
    user_id: int | None,
    now: datetime,
    allow_new_exposure: Callable[[], bool] | None = None,
) -> AssignmentResult:
    """The visitor's variant. Draft or stopped: everyone sees the control and nothing is
    stored, so a page can ask for an assignment unconditionally before and after the run.

    Running: the variant is a hash of (key, visitor_id), and the FIRST request records the
    exposure, whether or not the visitor's cookie existed before this request. Recording only
    on a later request (the stage 1 rule) kept exactly the visitors who came back, and coming
    back happens after seeing the treatment, so the arms were filtered by an outcome of the
    treatment itself (post-treatment selection).

    A visitor already recorded keeps their stored variant (no write, no budget used). A new
    exposure first asks `allow_new_exposure` (the API's per-IP budget, which bounds how far a
    client minting a fresh visitor id per request can inflate the table); when it says no,
    the visitor still gets the hash variant but is not counted. The API's budget also refuses
    that visitor on every later request for the experiment: recording them when they came back
    after the window would count only throttled visitors who return (returning happens after
    seeing the variant) and would miss a purchase made on the first visit. With that, the
    refusal depends only on the IP and arrival time, decided before the variant is shown, so
    for ordinary traffic it removes visitors from every arm alike. It does not protect against
    a client that picks its ids to land in one arm; the sample ratio check in the results
    is the detector for that (docs/decisions/0002)."""
    experiment = repo.get_experiment_by_key(session, key)
    if experiment is None:
        raise NotFound("experiment")
    variants = domain.parse_variants(experiment.variants)
    if experiment.status != "running":
        return AssignmentResult(experiment.key, variants[0].key, recorded=False)
    existing = repo.get_assignment(session, experiment_id=experiment.id, visitor_id=visitor_id)
    if existing is not None:
        return AssignmentResult(experiment.key, existing, recorded=True)
    variant = domain.assign_variant(experiment.key, visitor_id, variants)
    if allow_new_exposure is not None and not allow_new_exposure():
        log.warning("experiments.exposure_throttled", experiment=experiment.key)
        return AssignmentResult(experiment.key, variant, recorded=False, throttled=True)
    stored = repo.assign_once(
        session, experiment_id=experiment.id, visitor_id=visitor_id, user_id=user_id, variant=variant, at=now
    )
    session.commit()
    return AssignmentResult(experiment.key, stored, recorded=True)


# ---------- Results ----------


@dataclass(frozen=True)
class VariantStats:
    key: str
    weight: int
    is_control: bool
    visitors: int
    conversions: int
    conversion_rate: float
    revenue_cents: int
    revenue_per_visitor_cents: int
    comparison: domain.ZTest | None
    warnings: list[str]


def compute_results(variants: list[domain.Variant], counts: list[repo.VariantCounts]) -> list[VariantStats]:
    """Pure: join the defined variants with the SQL counts (a variant nobody saw gets zeros),
    then compare each non-control variant with the control."""
    by_key = {c.variant: c for c in counts}
    empty = repo.VariantCounts("", 0, 0, 0)
    control = by_key.get(variants[0].key, empty)
    out: list[VariantStats] = []
    for i, v in enumerate(variants):
        c = by_key.get(v.key, empty)
        out.append(
            VariantStats(
                key=v.key,
                weight=v.weight,
                is_control=i == 0,
                visitors=c.visitors,
                conversions=c.conversions,
                conversion_rate=(c.conversions / c.visitors) if c.visitors else 0.0,
                revenue_cents=c.revenue_cents,
                revenue_per_visitor_cents=domain.per_visitor_cents(c.revenue_cents, c.visitors),
                comparison=None
                if i == 0
                else domain.two_proportion_z_test(control.conversions, control.visitors, c.conversions, c.visitors),
                warnings=domain.sample_warnings(c.visitors, c.conversions),
            )
        )
    return out


def sample_ratio(stats: list[VariantStats]) -> domain.SampleRatioCheck | None:
    """Did the visitors split the way the weights say? Pure, on the computed stats."""
    return domain.sample_ratio_check([s.visitors for s in stats], [s.weight for s in stats])


def result_warnings(check: domain.SampleRatioCheck | None) -> list[str]:
    """Experiment-level warnings for the results page."""
    if check is None or not check.mismatch:
        return []
    return [
        f"sample ratio mismatch (chi-square p = {check.p_value:.2g}): visitors did not split by the weights, so"
        " the arms are not comparable and no comparison should be trusted until the cause is found (spoofed or"
        " lost exposures, a broken assignment path)"
    ]


def results(session: Session, experiment_id: int) -> tuple[ExperimentRow, list[VariantStats]]:
    experiment = _get(session, experiment_id)
    variants = domain.parse_variants(experiment.variants)
    return experiment, compute_results(variants, repo.experiment_counts(session, experiment_id))
