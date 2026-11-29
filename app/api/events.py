"""Public tracking events. Also home of the anonymous visitor cookie (sf_vid), which the
events and experiments endpoints set when it's missing."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.ratelimit import rate_limit
from app.schemas.analytics import EventBatchIn, EventIn, EventsAccepted
from app.schemas.common import ErrorResponse
from app.services import analytics as service

router = APIRouter(tags=["analytics"])


def visitor_id(request: Request, response: Response) -> str:
    """The visitor's anonymous id from the sf_vid cookie, or a new one set on the response.
    Readable by JS on purpose (the frontend may send it along); SameSite=Lax; one year."""
    current = request.cookies.get(service.VISITOR_COOKIE)
    if service.is_valid_visitor_id(current):
        assert current is not None
        return current
    new = service.new_visitor_id()
    response.set_cookie(
        service.VISITOR_COOKIE,
        new,
        max_age=service.VISITOR_COOKIE_MAX_AGE,
        httponly=False,
        samesite="lax",
        secure=get_settings().session_cookie_secure,
        path="/",
    )
    return new


VisitorId = Annotated[str, Depends(visitor_id)]

_ERRORS: dict[int | str, dict[str, object]] = {422: {"model": ErrorResponse}, 429: {"model": ErrorResponse}}


@router.post(
    "/events",
    operation_id="trackEvent",
    status_code=202,
    response_model=EventsAccepted,
    responses=_ERRORS,
    dependencies=[rate_limit("events", 300, 60)],
)
def track_event(body: EventIn, db: DB, user: OptionalUser, visitor: VisitorId, clock: ClockDep) -> EventsAccepted:
    """Record one client-side event for this visitor (and the logged-in user, if any)."""
    accepted = service.record_events(
        db,
        visitor_id=visitor,
        user_id=(user.id or None) if user else None,
        events=[(body.name, body.properties)],
        now=clock.now(),
    )
    return EventsAccepted(accepted=accepted, visitor_id=visitor)


@router.post(
    "/events/batch",
    operation_id="trackEventsBatch",
    status_code=202,
    response_model=EventsAccepted,
    responses=_ERRORS,
    dependencies=[rate_limit("events_batch", 60, 60)],
)
def track_events_batch(
    body: EventBatchIn, db: DB, user: OptionalUser, visitor: VisitorId, clock: ClockDep
) -> EventsAccepted:
    """Record up to 50 events in one request (e.g. flushed on page hide)."""
    accepted = service.record_events(
        db,
        visitor_id=visitor,
        user_id=(user.id or None) if user else None,
        events=[(e.name, e.properties) for e in body.events],
        now=clock.now(),
    )
    return EventsAccepted(accepted=accepted, visitor_id=visitor)
