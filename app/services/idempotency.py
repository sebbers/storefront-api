"""Idempotency keys for endpoints that move money (SPEC `idempotency_keys`).

Flow for one request carrying `Idempotency-Key: k`:

1. `begin`: INSERT (scope, endpoint, k, request_hash) as `in_progress` ... ON CONFLICT DO
   NOTHING, and COMMIT, so a concurrent duplicate sees the row. If the row already existed:
     - different request hash  -> 422 idempotency_key_reused (same key, different body)
     - in_progress             -> 409 request_in_progress (the first one is still running)
     - completed               -> Replay: return the stored status code and body
   An expired row is deleted first and the key starts fresh.
2. The endpoint does its work. Where it commits something a retry must resume rather than
   redo (checkout's pending order), it calls `save_checkpoint` in that same transaction.
3. `complete` stores the response with status `completed`.
4. On failure, `abandon`: with no checkpoint the row is deleted (nothing happened, the client
   may retry with the same key); with a checkpoint it is marked resumable, and the next
   retry claims it with a conditional UPDATE (so two retries can't both resume).

A process that dies between 1 and 3 leaves the row in_progress until it expires: the same key
gets 409 until then. That is the safe failure (never a second charge).

The SQL lives here rather than in a repository: this is infrastructure like the job queue,
not an aggregate of its own.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.errors import AppError, Conflict

TTL = timedelta(hours=24)


@dataclass(frozen=True)
class Started:
    record_id: int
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
    inserted = session.execute(
        text(
            """
            INSERT INTO idempotency_keys (key, user_id, scope, endpoint, request_hash, expires_at)
            VALUES (:key, :user_id, :scope, :endpoint, :hash, :expires)
            ON CONFLICT (scope, endpoint, key) DO NOTHING
            RETURNING id
            """
        ),
        {**params, "user_id": user_id, "hash": req_hash, "expires": now + TTL},
    ).scalar()
    if inserted is not None:
        session.commit()
        return Started(int(inserted))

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
    body = row.response_body or {}
    if body.get("resumable"):
        claimed = session.execute(
            text(
                """
                UPDATE idempotency_keys
                   SET response_body = jsonb_set(response_body, '{resumable}', 'false')
                 WHERE id = :id AND status = 'in_progress' AND (response_body->>'resumable')::boolean
                RETURNING response_body
                """
            ),
            {"id": row.id},
        ).scalar()
        session.commit()
        if claimed is not None:
            return Started(int(row.id), checkpoint=dict(claimed.get("checkpoint") or {}))
    raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")


def save_checkpoint(session: Session, record_id: int, checkpoint: dict[str, Any]) -> None:
    """Remember a committed step, in the caller's transaction (so it commits with that step)."""
    session.execute(
        text(
            "UPDATE idempotency_keys SET response_body = CAST(:body AS jsonb) WHERE id = :id AND status = 'in_progress'"
        ),
        {"body": json.dumps({"checkpoint": checkpoint, "resumable": False}), "id": record_id},
    )


def complete(session: Session, record_id: int, status_code: int, body: dict[str, Any]) -> None:
    """Store the response, in the caller's transaction."""
    session.execute(
        text(
            "UPDATE idempotency_keys SET status = 'completed', response_code = :code,"
            " response_body = CAST(:body AS jsonb) WHERE id = :id"
        ),
        {"code": status_code, "body": json.dumps(body, default=str), "id": record_id},
    )


def abandon(session: Session, record_id: int) -> None:
    """The request failed. Roll back its open work, then either free the key (nothing was
    committed) or leave it resumable (a checkpoint was), and commit."""
    session.rollback()
    body = session.execute(
        text("SELECT response_body FROM idempotency_keys WHERE id = :id AND status = 'in_progress'"),
        {"id": record_id},
    ).scalar()
    if body and body.get("checkpoint"):
        session.execute(
            text(
                "UPDATE idempotency_keys SET response_body = jsonb_set(response_body, '{resumable}', 'true')"
                " WHERE id = :id"
            ),
            {"id": record_id},
        )
    else:
        session.execute(
            text("DELETE FROM idempotency_keys WHERE id = :id AND status = 'in_progress'"), {"id": record_id}
        )
    session.commit()
