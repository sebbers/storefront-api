"""Idempotency keys for endpoints that move money (SPEC `idempotency_keys`).

Flow for one request carrying `Idempotency-Key: k`:

1. `begin`: INSERT (scope, endpoint, k, request_hash) as `in_progress` ... ON CONFLICT DO
   NOTHING, and COMMIT, so a concurrent duplicate sees the row. The new row carries a lease
   (a random token and `locked_until`, kept in response_body while in progress: the schema
   has no column for it). If the row already existed:
     - different request hash  -> 422 idempotency_key_reused (same key, different body)
     - completed               -> Replay: return the stored status code and body
     - in_progress, resumable or lease expired -> claimed with a conditional UPDATE that
       takes a new lease (so two retries can't both take it); the retry resumes from the
       checkpoint if there is one, or starts over if nothing was committed
     - in_progress, lease live -> 409 request_in_progress (the first one is still running)
   An expired row (past `expires_at`) is deleted first and the key starts fresh.
2. The endpoint does its work. Where it commits something a retry must resume rather than
   redo (checkout's pending order), it calls `save_checkpoint` in that same transaction,
   which also extends the lease. If the lease was lost meanwhile, save_checkpoint raises, so
   the step rolls back and only the new holder carries on.
3. `complete` stores the response with status `completed`.
4. On a failure we catch, `abandon`: with no checkpoint the row is deleted (nothing happened,
   the client may retry with the same key); with a checkpoint it is marked resumable.

A process that dies outright (OOM, SIGKILL, eviction) between 1 and 3 never runs `abandon`.
Its lease runs out after LEASE and the next retry with the same key claims the row and
resumes. That is safe because everything after the checkpoint is idempotent on its own
(the provider calls use keys derived from the order id), so a resumed request can't charge
twice. complete, abandon and save_checkpoint only touch the row while they hold its lease.

The SQL lives here rather than in a repository: this is infrastructure like the job queue,
not an aggregate of its own.
"""

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import execute_count
from app.errors import AppError, Conflict

TTL = timedelta(hours=24)
# Longer than any healthy request (provider calls included) takes; a holder silent for this
# long is treated as dead.
LEASE = timedelta(minutes=5)


@dataclass(frozen=True)
class Started:
    record_id: int
    lease: str  # this request's claim on the row
    checkpoint: dict[str, Any] | None = None  # set when resuming an interrupted request


@dataclass(frozen=True)
class Replay:
    status_code: int
    body: dict[str, Any]


def request_hash(body: Any) -> bytes:
    """SHA-256 of the canonical JSON of the request body."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()).digest()


def validate_key(key: str | None) -> str:
    if key is None or not key.strip():
        raise AppError("idempotency_key_required", "This request needs an Idempotency-Key header", status=400)
    key = key.strip()
    if not 8 <= len(key) <= 255:
        raise AppError(
            "idempotency_key_invalid", "Idempotency-Key must be 8 to 255 characters", field="Idempotency-Key"
        )
    return key


def _lease_fields(now: datetime) -> tuple[str, str]:
    return secrets.token_hex(16), (now + LEASE).isoformat()


def begin(
    session: Session,
    *,
    scope: str,
    user_id: int | None,
    endpoint: str,
    key: str,
    req_hash: bytes,
    now: datetime,
) -> Started | Replay:
    params = {"scope": scope, "endpoint": endpoint, "key": key}
    session.execute(
        text(
            "DELETE FROM idempotency_keys WHERE scope = :scope AND endpoint = :endpoint AND key = :key"
            " AND expires_at <= :now"
        ),
        {**params, "now": now},
    )
    lease, locked_until = _lease_fields(now)
    inserted = session.execute(
        text(
            """
            INSERT INTO idempotency_keys (key, user_id, scope, endpoint, request_hash, expires_at, response_body)
            VALUES (:key, :user_id, :scope, :endpoint, :hash, :expires, CAST(:body AS jsonb))
            ON CONFLICT (scope, endpoint, key) DO NOTHING
            RETURNING id
            """
        ),
        {
            **params,
            "user_id": user_id,
            "hash": req_hash,
            "expires": now + TTL,
            "body": json.dumps({"lease": lease, "locked_until": locked_until}),
        },
    ).scalar()
    if inserted is not None:
        session.commit()
        return Started(int(inserted), lease)

    row = session.execute(
        text(
            "SELECT id, request_hash, status, response_code, response_body FROM idempotency_keys"
            " WHERE scope = :scope AND endpoint = :endpoint AND key = :key"
        ),
        params,
    ).one()
    session.commit()
    if bytes(row.request_hash) != req_hash:
        raise AppError(
            "idempotency_key_reused",
            "This Idempotency-Key was already used for a different request",
            status=422,
        )
    if row.status == "completed":
        return Replay(int(row.response_code), dict(row.response_body))

    # In progress. Take it over if its holder gave it up (resumable) or went silent (lease out).
    claimed = session.execute(
        text(
            """
            UPDATE idempotency_keys
               SET response_body = COALESCE(response_body, '{}'::jsonb)
                                   || jsonb_build_object('lease', CAST(:lease AS text),
                                                         'locked_until', CAST(:locked_until AS text),
                                                         'resumable', false)
             WHERE id = :id AND status = 'in_progress'
               AND (COALESCE((response_body->>'resumable')::boolean, false)
                    OR COALESCE((response_body->>'locked_until')::timestamptz, created_at + :lease_length) <= :now)
            RETURNING response_body
            """
        ),
        {"id": row.id, "lease": lease, "locked_until": locked_until, "lease_length": LEASE, "now": now},
    ).scalar()
    session.commit()
    if claimed is not None:
        checkpoint = claimed.get("checkpoint")
        return Started(int(row.id), lease, checkpoint=dict(checkpoint) if checkpoint else None)
    raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")


def save_checkpoint(session: Session, started: Started, checkpoint: dict[str, Any], *, now: datetime) -> None:
    """Remember a committed step, in the caller's transaction (so it commits with that step),
    and extend the lease. Raises request_in_progress if another request took the key over, so
    the caller rolls the step back."""
    updated = execute_count(
        session,
        text(
            "UPDATE idempotency_keys SET response_body = CAST(:body AS jsonb)"
            " WHERE id = :id AND status = 'in_progress' AND response_body->>'lease' = :lease"
        ),
        {
            "body": json.dumps(
                {
                    "checkpoint": checkpoint,
                    "resumable": False,
                    "lease": started.lease,
                    "locked_until": (now + LEASE).isoformat(),
                }
            ),
            "id": started.record_id,
            "lease": started.lease,
        },
    )
    if updated == 0:
        raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")


def complete(session: Session, started: Started, status_code: int, body: dict[str, Any]) -> bool:
    """Store the response, in the caller's transaction. False if the lease was lost: the
    request that took over completes the key with the same result."""
    return (
        execute_count(
            session,
            text(
                "UPDATE idempotency_keys SET status = 'completed', response_code = :code,"
                " response_body = CAST(:body AS jsonb)"
                " WHERE id = :id AND status = 'in_progress' AND response_body->>'lease' = :lease"
            ),
            {
                "code": status_code,
                "body": json.dumps(body, default=str),
                "id": started.record_id,
                "lease": started.lease,
            },
        )
        == 1
    )


def abandon(session: Session, started: Started) -> None:
    """The request failed. Roll back its open work, then either free the key (nothing was
    committed) or leave it resumable (a checkpoint was), and commit. A request that lost its
    lease leaves the row to the new holder."""
    session.rollback()
    params = {"id": started.record_id, "lease": started.lease}
    body = session.execute(
        text(
            "SELECT response_body FROM idempotency_keys"
            " WHERE id = :id AND status = 'in_progress' AND response_body->>'lease' = :lease"
        ),
        params,
    ).scalar()
    if body is not None and body.get("checkpoint"):
        session.execute(
            text(
                "UPDATE idempotency_keys SET response_body = jsonb_set(response_body, '{resumable}', 'true')"
                " WHERE id = :id AND response_body->>'lease' = :lease"
            ),
            params,
        )
    elif body is not None:
        session.execute(
            text(
                "DELETE FROM idempotency_keys"
                " WHERE id = :id AND status = 'in_progress' AND response_body->>'lease' = :lease"
            ),
            params,
        )
    session.commit()
