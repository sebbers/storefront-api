"""Admin webhook inbox: list, payload viewer, replay."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.auth.deps import Admin, actor_id, require_admin
from app.deps import DB
from app.schemas.admin_ops import AdminWebhookEvent, AdminWebhookEventDetail, WebhookReplay, WebhookStatus
from app.schemas.common import ErrorResponse, Page
from app.services import admin_ops as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}


@router.get(
    "/webhook-events",
    operation_id="listAdminWebhookEvents",
    response_model=Page[AdminWebhookEvent],
    responses={**ERRORS, 400: {"model": ErrorResponse}},
)
def list_webhook_events(
    db: DB,
    type: Annotated[str | None, Query(description="Exact event type, e.g. payment_intent.succeeded")] = None,
    status: Annotated[WebhookStatus | None, Query()] = None,
    provider: Annotated[str | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminWebhookEvent]:
    """Newest first. processed: handled; failed: the last attempt raised; pending: not yet run."""
    return service.list_webhook_events(db, type=type, status=status, provider=provider, after=after, limit=limit)


@router.get(
    "/webhook-events/{event_id}",
    operation_id="getAdminWebhookEvent",
    response_model=AdminWebhookEventDetail,
    responses=NOT_FOUND,
)
def get_webhook_event(event_id: int, db: DB) -> AdminWebhookEventDetail:
    """The event with its full payload."""
    return service.get_webhook_event(db, event_id)


@router.post(
    "/webhook-events/{event_id}/replay",
    operation_id="replayWebhookEvent",
    response_model=WebhookReplay,
    status_code=status.HTTP_202_ACCEPTED,
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
def replay_webhook_event(event_id: int, db: DB, user: Admin) -> WebhookReplay:
    """Enqueue processing again. Safe to repeat: processing is idempotent, so an event that
    was already processed changes nothing."""
    return service.replay_webhook_event(db, event_id, actor_id=actor_id(user))
