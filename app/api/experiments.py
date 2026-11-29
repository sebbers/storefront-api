"""Public experiment assignment: which variant should this visitor see?"""

from fastapi import APIRouter, Path

from app.api.events import VisitorId
from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.deps import DB
from app.schemas.analytics import Assignment
from app.schemas.common import ErrorResponse
from app.services import experiments as service

router = APIRouter(tags=["experiments"])


@router.get(
    "/experiments/{key}/assignment",
    operation_id="getExperimentAssignment",
    response_model=Assignment,
    responses={404: {"model": ErrorResponse}},
)
def get_assignment(
    db: DB,
    user: OptionalUser,
    visitor: VisitorId,
    clock: ClockDep,
    key: str = Path(pattern=r"^[a-z0-9_-]{1,64}$"),
) -> Assignment:
    """The visitor's variant. While the experiment runs, the first call records the exposure
    and later calls return the same variant. Draft or stopped experiments return the control
    without recording anything."""
    result = service.assign(
        db, key=key, visitor_id=visitor, user_id=(user.id or None) if user else None, now=clock.now()
    )
    return Assignment(
        experiment_key=result.experiment_key, variant=result.variant, recorded=result.recorded, visitor_id=visitor
    )
