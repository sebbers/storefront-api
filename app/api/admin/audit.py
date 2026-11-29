"""Admin audit log viewer."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.auth.deps import require_admin
from app.deps import DB
from app.schemas.admin_ops import AdminAuditEntry
from app.schemas.common import ErrorResponse, Page
from app.services import admin_ops as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse},
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
}


@router.get("/audit", operation_id="listAdminAudit", response_model=Page[AdminAuditEntry], responses=ERRORS)
def list_audit(
    db: DB,
    actor_id: Annotated[int | None, Query()] = None,
    entity_type: Annotated[str | None, Query(description="e.g. order, payment, product, job")] = None,
    entity_id: Annotated[int | None, Query()] = None,
    action: Annotated[str | None, Query(description="Exact action, e.g. order.paid")] = None,
    from_: Annotated[datetime | None, Query(alias="from", description="At or after (UTC if no offset)")] = None,
    to: Annotated[datetime | None, Query(description="Before (UTC if no offset)")] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminAuditEntry]:
    """Newest first."""
    return service.list_audit(
        db,
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        created_from=from_,
        created_to=to,
        after=after,
        limit=limit,
    )
