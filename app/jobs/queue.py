"""Postgres-backed job queue.

- enqueue: in the caller's transaction (the transactional outbox: the job exists iff the
  change that caused it committed). A dedupe_key makes enqueueing idempotent.
- claim: `FOR UPDATE SKIP LOCKED`, so many workers pull disjoint jobs without blocking each
  other. A claimed job gets a lease (`locked_until`); if the worker dies, the job becomes
  claimable again when the lease expires (C7).
- complete / fail: fail retries with exponential backoff and goes `dead` after max_attempts.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import execute_count

log = structlog.get_logger()


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


def enqueue(
    session: Session,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    run_at: datetime | None = None,
    max_attempts: int = 5,
) -> int | None:
    """Returns the new job id, or None if a job with this dedupe_key already exists."""
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    row = session.execute(
        text(
            """
            INSERT INTO jobs (kind, payload, dedupe_key, run_at, max_attempts, request_id)
            VALUES (:kind, CAST(:payload AS jsonb), :dedupe_key, coalesce(:run_at, now()),
                    :max_attempts, :request_id)
            ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
            RETURNING id
            """
        ),
        {
            "kind": kind,
            "payload": json.dumps(payload or {}, default=str),
            "dedupe_key": dedupe_key,
            "run_at": run_at,
            "max_attempts": max_attempts,
            "request_id": request_id,
        },
    ).scalar()
    return int(row) if row is not None else None


def status_by_dedupe_key(session: Session, dedupe_key: str) -> str | None:
    """The status of the job enqueued with this dedupe key, or None if there is none."""
    value = session.execute(text("SELECT status FROM jobs WHERE dedupe_key = :k"), {"k": dedupe_key}).scalar()
    return str(value) if value is not None else None


def claim(session: Session, worker_id: str, *, now: datetime, lease_seconds: int = 60, limit: int = 1) -> list[Job]:
    """Claim ready jobs (queued and due, or running with an expired lease) and commit, so the
    lease is visible to other workers before the handler runs."""
    rows = session.execute(
        text(
            """
            WITH ready AS (
                SELECT id FROM jobs
                 WHERE (status = 'queued' AND run_at <= :now)
                    OR (status = 'running' AND locked_until < :now)
                 ORDER BY run_at, id
                 LIMIT :limit
                 FOR UPDATE SKIP LOCKED
            )
            UPDATE jobs j
               SET status = 'running', locked_by = :worker, attempts = j.attempts + 1,
                   locked_until = :now + make_interval(secs => :lease), updated_at = :now
              FROM ready WHERE j.id = ready.id
            RETURNING j.id, j.kind, j.payload, j.attempts, j.max_attempts
            """
        ),
        {"now": now, "worker": worker_id, "lease": lease_seconds, "limit": limit},
    ).all()
    session.commit()
    return [Job(r.id, r.kind, r.payload, r.attempts, r.max_attempts) for r in rows]


def complete(session: Session, job_id: int, worker_id: str, *, now: datetime) -> bool:
    """Mark done. False if this worker no longer holds the lease (it expired and another
    worker took the job), in which case the caller's work must already be idempotent."""
    done = execute_count(
        session,
        text(
            """
            UPDATE jobs SET status = 'succeeded', locked_by = NULL, locked_until = NULL,
                   finished_at = :now, updated_at = :now, last_error = NULL
             WHERE id = :id AND status = 'running' AND locked_by = :worker
            """
        ),
        {"id": job_id, "worker": worker_id, "now": now},
    )
    return bool(done)


def backoff(attempts: int) -> timedelta:
    """30s, 2m, 8m, 32m, ... capped at 6h."""
    return timedelta(seconds=min(30 * 4 ** max(attempts - 1, 0), 6 * 3600))


def fail(session: Session, job_id: int, worker_id: str, error: str, *, now: datetime) -> str:
    """Record a failure. Returns the new status: 'queued' (will retry) or 'dead'."""
    row = session.execute(
        text("SELECT attempts, max_attempts FROM jobs WHERE id = :id AND locked_by = :worker FOR UPDATE"),
        {"id": job_id, "worker": worker_id},
    ).one_or_none()
    if row is None:
        return "lost_lease"
    dead = row.attempts >= row.max_attempts
    session.execute(
        text(
            """
            UPDATE jobs SET status = :status, locked_by = NULL, locked_until = NULL,
                   last_error = :error, run_at = :run_at, updated_at = :now,
                   finished_at = CASE WHEN :status = 'dead' THEN :now END
             WHERE id = :id
            """
        ),
        {
            "id": job_id,
            "status": "dead" if dead else "queued",
            "error": error[:4000],
            "run_at": now + backoff(row.attempts),
            "now": now,
        },
    )
    return "dead" if dead else "queued"


def retry_dead(session: Session, job_id: int) -> bool:
    """Admin action: put a dead job back in the queue with a fresh attempt budget."""
    return bool(
        execute_count(
            session,
            text(
                "UPDATE jobs SET status = 'queued', attempts = 0, run_at = now(), last_error = NULL,"
                " finished_at = NULL, updated_at = now() WHERE id = :id AND status IN ('dead', 'failed')"
            ),
            {"id": job_id},
        )
    )
