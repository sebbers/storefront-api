"""Admin job queue: list, detail, retry a dead job, stats."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.schemas.admin_ops import AdminJob, AdminJobDetail, JobStats, JobStatus
from app.schemas.common import ErrorResponse, Page
from app.services import admin_ops as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}


@router.get("/jobs/stats", operation_id="getAdminJobStats", response_model=JobStats, responses=ERRORS)
def job_stats(db: DB, clock: ClockDep) -> JobStats:
    """Counts by status and by kind, and how long the oldest due job has been waiting."""
    return service.job_stats(db, now=clock.now())


@router.get(
    "/jobs",
    operation_id="listAdminJobs",
    response_model=Page[AdminJob],
    responses={**ERRORS, 400: {"model": ErrorResponse}},
)
def list_jobs(
    db: DB,
    status: Annotated[JobStatus | None, Query()] = None,
    kind: Annotated[str | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminJob]:
    """Newest first."""
    return service.list_jobs(db, status=status, kind=kind, after=after, limit=limit)


@router.get("/jobs/{job_id}", operation_id="getAdminJob", response_model=AdminJobDetail, responses=NOT_FOUND)
def get_job(job_id: int, db: DB) -> AdminJobDetail:
    """The job with its payload."""
    return service.get_job(db, job_id)


@router.post(
    "/jobs/{job_id}/retry",
    operation_id="retryAdminJob",
    response_model=AdminJobDetail,
    responses={**NOT_FOUND, 409: {"model": ErrorResponse, "description": "job_not_retryable"}},
)
def retry_job(job_id: int, db: DB, user: Admin) -> AdminJobDetail:
    """Re-queue a dead or failed job with a fresh attempt budget."""
    return service.retry_job(db, job_id, actor_id=actor_id(user))
