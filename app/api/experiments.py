"""Public experiment assignment: which variant should this visitor see?"""

from fastapi import APIRouter, Path

from app.api.events import CurrentVisitor
from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.deps import DB
from app.ratelimit import rate_limit
from app.schemas.analytics import Assignment
from app.schemas.common import ErrorResponse
from app.services import experiments as service

router = APIRouter(tags=["experiments"])


@router.get(
    "/experiments/{key}/assignment",
    operation_id="getExperimentAssignment",
    response_model=Assignment,
    responses={404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
    dependencies=[rate_limit("experiment_assignment", 300, 60)],
)
def get_assignment(
    db: DB,
    user: OptionalUser,
    visitor: CurrentVisitor,
    clock: ClockDep,
    key: str = Path(pattern=r"^[a-z0-9_-]{1,64}$"),
) -> Assignment:
    """The visitor's variant. While the experiment runs, a request that carries the sf_vid
    cookie records the exposure (once; later calls return the same variant). A request without
    the cookie gets a new sf_vid and its variant but records nothing: crawlers, link
    prefetchers and scripts that never keep cookies would otherwise add a zero-conversion
    visitor on every call. The variant is a hash of the visitor id, so the next call (with the
    cookie) records the variant this one returned. Draft or stopped experiments return the
    control without recording anything."""
    result = service.assign(
        db,
        key=key,
        visitor_id=visitor.id,
        user_id=(user.id or None) if user else None,
        now=clock.now(),
        record=not visitor.is_new,
    )
    return Assignment(
        experiment_key=result.experiment_key, variant=result.variant, recorded=result.recorded, visitor_id=visitor.id
    )
