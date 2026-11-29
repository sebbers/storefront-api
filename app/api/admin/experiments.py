"""Admin: experiments. Every change is audited (in the service, same transaction)."""

from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.auth.deps import Admin, actor_id
from app.clock import ClockDep
from app.deps import DB
from app.domain.experiments import parse_variants
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories.analytics import ExperimentRow
from app.schemas.analytics import (
    Comparison,
    Experiment,
    ExperimentCreate,
    ExperimentPreset,
    ExperimentResults,
    ExperimentSeed,
    ExperimentStatus,
    ExperimentUpdate,
    SampleRatio,
    VariantOut,
    VariantResult,
)
from app.schemas.common import ErrorResponse, Page
from app.services import experiments as service

router = APIRouter(prefix="/admin/experiments", tags=["admin", "experiments"])

_NOT_FOUND: dict[int | str, dict[str, object]] = {404: {"model": ErrorResponse}}
_CONFLICT: dict[int | str, dict[str, object]] = {404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}}


def to_schema(x: ExperimentRow) -> Experiment:
    variants = parse_variants(x.variants)
    return Experiment(
        id=x.id,
        key=x.key,
        description=x.description,
        variants=[VariantOut(key=v.key, weight=v.weight) for v in variants],
        control=variants[0].key,
        status=x.status,
        started_at=x.started_at,
        stopped_at=x.stopped_at,
        created_at=x.created_at,
    )


@router.get("", operation_id="adminListExperiments", response_model=Page[Experiment])
def list_experiments(
    db: DB,
    admin: Admin,
    status: ExperimentStatus | None = None,
    after: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[Experiment]:
    cursor = decode_cursor(after)
    after_id = int(cursor[0]) if cursor else None
    rows, next_id = service.list_page(db, status=status, after_id=after_id, limit=clamp_limit(limit))
    return Page[Experiment](
        items=[to_schema(r) for r in rows], next_cursor=encode_cursor(next_id) if next_id is not None else None
    )


@router.post(
    "",
    operation_id="adminCreateExperiment",
    status_code=201,
    response_model=Experiment,
    responses={409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
def create_experiment(body: ExperimentCreate, db: DB, admin: Admin) -> Experiment:
    """Create a draft. The first variant is the control."""
    created = service.create(
        db,
        key=body.key,
        description=body.description,
        variants=[v.model_dump() for v in body.variants],
        actor_id=actor_id(admin),
    )
    return to_schema(created)


@router.post(
    "/seed-pricing-page",
    operation_id="adminSeedPricingPageExperiment",
    response_model=ExperimentSeed,
)
def seed_pricing_page(db: DB, admin: Admin, clock: ClockDep) -> ExperimentSeed:
    """Make sure the "pricing_page" experiment (control / annual_first, 50/50) exists and is
    running, so the deployed demo has it. Safe to call repeatedly: creates it if missing,
    starts it if it's a draft, and leaves a running or stopped one (and its variants) alone.
    Every change is audited."""
    experiment, created, started = service.seed_pricing_page(db, actor_id=actor_id(admin), now=clock.now())
    return ExperimentSeed(experiment=to_schema(experiment), created=created, started=started)


@router.post(
    "/presets/pricing-page",
    operation_id="adminEnsurePricingPageExperiment",
    response_model=ExperimentPreset,
    deprecated=True,
)
def ensure_pricing_page(db: DB, admin: Admin) -> ExperimentPreset:
    """Deprecated: use adminSeedPricingPageExperiment, which also starts it. Creates the
    "pricing_page" experiment as a draft if it doesn't exist yet. Safe to call repeatedly."""
    experiment, created = service.ensure_pricing_page(db, actor_id=actor_id(admin))
    return ExperimentPreset(experiment=to_schema(experiment), created=created)


@router.get("/{experiment_id}", operation_id="adminGetExperiment", response_model=Experiment, responses=_NOT_FOUND)
def get_experiment(experiment_id: int, db: DB, admin: Admin) -> Experiment:
    return to_schema(service.get(db, experiment_id))


@router.patch("/{experiment_id}", operation_id="adminUpdateExperiment", response_model=Experiment, responses=_CONFLICT)
def update_experiment(experiment_id: int, body: ExperimentUpdate, db: DB, admin: Admin) -> Experiment:
    """Description any time; variants only while it's a draft (409 otherwise)."""
    updated = service.update(
        db,
        experiment_id,
        description=body.description,
        variants=None if body.variants is None else [v.model_dump() for v in body.variants],
        actor_id=actor_id(admin),
    )
    return to_schema(updated)


@router.delete(
    "/{experiment_id}",
    operation_id="adminDeleteExperiment",
    status_code=204,
    response_class=Response,
    responses=_CONFLICT,
)
def delete_experiment(experiment_id: int, db: DB, admin: Admin) -> Response:
    """Drafts only (409 otherwise): a started experiment's exposures are kept."""
    service.delete(db, experiment_id, actor_id=actor_id(admin))
    return Response(status_code=204)


@router.post(
    "/{experiment_id}/start", operation_id="adminStartExperiment", response_model=Experiment, responses=_CONFLICT
)
def start_experiment(experiment_id: int, db: DB, admin: Admin, clock: ClockDep) -> Experiment:
    """draft -> running. Visitors start being assigned and recorded."""
    return to_schema(service.transition(db, experiment_id, "start", actor_id=actor_id(admin), now=clock.now()))


@router.post(
    "/{experiment_id}/stop", operation_id="adminStopExperiment", response_model=Experiment, responses=_CONFLICT
)
def stop_experiment(experiment_id: int, db: DB, admin: Admin, clock: ClockDep) -> Experiment:
    """running -> stopped. Everyone sees the control again; results freeze at this moment."""
    return to_schema(service.transition(db, experiment_id, "stop", actor_id=actor_id(admin), now=clock.now()))


@router.get(
    "/{experiment_id}/results",
    operation_id="adminGetExperimentResults",
    response_model=ExperimentResults,
    responses=_NOT_FOUND,
)
def get_results(experiment_id: int, db: DB, admin: Admin) -> ExperimentResults:
    """Per variant: visitors, conversions, conversion rate, revenue per visitor, and a
    two-proportion z-test against the control with a 95% interval for the difference. Also a
    sample ratio mismatch check of the visitor split against the weights: when it fails, the
    arms are not comparable (e.g. spoofed exposures pushed into one arm) and `warnings` says so."""
    experiment, stats = service.results(db, experiment_id)
    srm = service.sample_ratio(stats)
    return ExperimentResults(
        experiment=to_schema(experiment),
        variants=[
            VariantResult(
                key=s.key,
                weight=s.weight,
                is_control=s.is_control,
                visitors=s.visitors,
                conversions=s.conversions,
                conversion_rate=s.conversion_rate,
                revenue_cents=s.revenue_cents,
                revenue_per_visitor_cents=s.revenue_per_visitor_cents,
                currency=service.CURRENCY,
                comparison=None
                if s.comparison is None
                else Comparison(
                    diff=s.comparison.diff,
                    relative_lift=s.comparison.relative_lift,
                    z=s.comparison.z,
                    p_value=s.comparison.p_value,
                    ci_low=s.comparison.ci_low,
                    ci_high=s.comparison.ci_high,
                    significant=s.comparison.significant,
                ),
                warnings=s.warnings,
            )
            for s in stats
        ],
        sample_ratio=None
        if srm is None
        else SampleRatio(
            expected_visitors=list(srm.expected),
            chi_square=srm.chi_square,
            degrees_of_freedom=srm.degrees_of_freedom,
            p_value=srm.p_value,
            mismatch=srm.mismatch,
        ),
        warnings=service.result_warnings(srm),
        method=service.METHOD,
    )
