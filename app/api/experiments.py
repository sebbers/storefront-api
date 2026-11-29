"""Public experiment assignment: which variant should this visitor see?"""

from collections.abc import Callable

from fastapi import APIRouter, Path, Request

from app.api.events import CurrentVisitor
from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.deps import DB
from app.errors import AppError
from app.ratelimit import rate_limit
from app.schemas.analytics import Assignment
from app.schemas.common import ErrorResponse
from app.services import experiments as service

router = APIRouter(tags=["experiments"])

# Every assignment call from one IP: 300 a minute, then 429.
ASSIGNMENT_CALLS_PER_MINUTE = 300
# New exposures (visitor ids this experiment hasn't recorded yet) from one IP, per experiment.
# A real visitor needs one per experiment; 30 in 10 minutes leaves room for an office or a
# carrier NAT. Past it the call still answers with the visitor's variant, unrecorded.
NEW_EXPOSURES_PER_IP = 30
NEW_EXPOSURE_WINDOW_SECONDS = 600


def exposure_budget(request: Request, experiment_key: str) -> Callable[[], bool]:
    """A callable the service invokes only when it is about to record a new exposure, so known
    visitors and non-running experiments never spend the budget. Uses the foundation's per-IP
    fixed-window limiter (same client_ip rules, same in-process store)."""
    check = rate_limit(
        f"experiment_exposure:{experiment_key}", NEW_EXPOSURES_PER_IP, NEW_EXPOSURE_WINDOW_SECONDS
    ).dependency

    def allow() -> bool:
        try:
            check(request)
        except AppError:
            return False
        return True

    return allow


@router.get(
    "/experiments/{key}/assignment",
    operation_id="getExperimentAssignment",
    response_model=Assignment,
    responses={404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
    dependencies=[rate_limit("experiment_assignment", ASSIGNMENT_CALLS_PER_MINUTE, 60)],
)
def get_assignment(
    request: Request,
    db: DB,
    user: OptionalUser,
    visitor: CurrentVisitor,
    clock: ClockDep,
    key: str = Path(pattern=r"^[a-z0-9_-]{1,64}$"),
) -> Assignment:
    """The visitor's variant. While the experiment runs, the first request for a visitor
    records the exposure; later calls return the stored variant. Draft or stopped experiments
    return the control and record nothing.

    sf_vid contract: the frontend's Next.js middleware sets the sf_vid cookie before any API
    call (see app/api/events.py), because a first page view calls this endpoint and /events in
    parallel and two minted ids would split the visitor. A request without a valid cookie
    still gets a freshly minted sf_vid (set on the response), its exposure recorded under that
    id, a warning log and `visitor_minted: true`.

    Abuse bound: 300 calls a minute per IP (429 after), and per experiment at most 30 new
    exposures per IP in 10 minutes; past that the variant is returned with `recorded: false`.
    A client rotating IPs can still add visitors; see docs/decisions/0002."""
    result = service.assign(
        db,
        key=key,
        visitor_id=visitor.id,
        user_id=(user.id or None) if user else None,
        now=clock.now(),
        allow_new_exposure=exposure_budget(request, key),
    )
    return Assignment(
        experiment_key=result.experiment_key,
        variant=result.variant,
        recorded=result.recorded,
        visitor_id=visitor.id,
        visitor_minted=visitor.is_new,
    )
