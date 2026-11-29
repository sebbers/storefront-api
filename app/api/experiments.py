"""Public experiment assignment: which variant should this visitor see?"""

import threading
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, Path, Request

from app.api.events import CurrentVisitor
from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.deps import DB
from app.ratelimit import client_ip, rate_limit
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
# How many throttled (experiment, visitor) pairs to remember; the oldest are forgotten first.
MAX_THROTTLED_VISITORS = 200_000
# Counters kept before stale windows are pruned.
MAX_BUDGET_KEYS = 50_000


class ExposureBudget:
    """Per (experiment, IP) budget of new exposures in fixed windows, in process memory.

    It has its own store instead of app.ratelimit's: that store's cleanup deletes keys by
    comparing window indexes across limiters with different window sizes, so a 60-second
    limiter running while the store is large wipes every 600-second counter, and the budget
    would reset whenever the site (or a botnet) is busy. Here each (experiment, IP) key holds
    its own (window, count), and pruning only drops keys whose window has ended.

    A visitor refused once is remembered and refused on every later request for that
    experiment, even in a later window. Otherwise a throttled visitor would be counted only if
    they came back, with `assigned_at` after the visit where they saw the variant (and maybe
    bought): selection on returning, which happens after treatment, and a buyer recorded as a
    non-converter. The memory is per process and bounded (see docs/decisions/0002)."""

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: int,
        max_keys: int = MAX_BUDGET_KEYS,
        max_throttled: int = MAX_THROTTLED_VISITORS,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.max_throttled = max_throttled
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str], tuple[int, int]] = {}
        self._throttled: OrderedDict[tuple[str, str], None] = OrderedDict()

    def _window(self, now: datetime) -> int:
        return int(now.timestamp()) // self.window_seconds

    def allow(self, *, experiment_key: str, ip: str, visitor_id: str, now: datetime) -> bool:
        """Spend one new exposure for this IP and experiment, or refuse (and remember the
        visitor as throttled for this experiment)."""
        window = self._window(now)
        marker = (experiment_key, visitor_id)
        with self._lock:
            if marker in self._throttled:
                self._throttled.move_to_end(marker)
                return False
            key = (experiment_key, ip)
            current_window, count = self._counts.get(key, (window, 0))
            if current_window != window:
                count = 0
            if count >= self.limit:
                self._throttled[marker] = None
                while len(self._throttled) > self.max_throttled:
                    self._throttled.popitem(last=False)
                return False
            self._counts[key] = (window, count + 1)
            if len(self._counts) > self.max_keys:
                for stale in [k for k, (w, _) in self._counts.items() if w < window]:
                    del self._counts[stale]
            return True

    def is_throttled(self, experiment_key: str, visitor_id: str) -> bool:
        with self._lock:
            return (experiment_key, visitor_id) in self._throttled

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()
            self._throttled.clear()


EXPOSURE_BUDGET = ExposureBudget(limit=NEW_EXPOSURES_PER_IP, window_seconds=NEW_EXPOSURE_WINDOW_SECONDS)


def exposure_budget(request: Request, experiment_key: str, visitor_id: str, now: datetime) -> Callable[[], bool]:
    """A callable the service invokes only when it is about to record a new exposure, so known
    visitors and non-running experiments never spend the budget. The IP is the foundation's
    client_ip (same proxy rules as every rate limit)."""
    ip = client_ip(request)

    def allow() -> bool:
        return EXPOSURE_BUDGET.allow(experiment_key=experiment_key, ip=ip, visitor_id=visitor_id, now=now)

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
    exposures per IP in 10 minutes; past that the variant is returned with `recorded: false`,
    and that visitor stays unrecorded for this experiment on later requests too (counting them
    only if they come back would select on an outcome of the treatment). A client rotating IPs
    can still add visitors, or push them into one arm; the results endpoint's sample ratio
    check is the detector. See docs/decisions/0002."""
    now = clock.now()
    result = service.assign(
        db,
        key=key,
        visitor_id=visitor.id,
        user_id=(user.id or None) if user else None,
        now=now,
        allow_new_exposure=exposure_budget(request, key, visitor.id, now),
    )
    return Assignment(
        experiment_key=result.experiment_key,
        variant=result.variant,
        recorded=result.recorded,
        visitor_id=visitor.id,
        visitor_minted=visitor.is_new,
    )
