"""Append-only audit log. Every admin action and every money-moving system action writes a
row in the same transaction as the change it records."""

import json
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, default=str)


def record(
    session: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: int | None,
    actor_id: int | None = None,
    before: Any = None,
    after: Any = None,
) -> None:
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    session.execute(
        text(
            "INSERT INTO audit_log (actor_id, action, entity_type, entity_id, before, after, request_id)"
            " VALUES (:actor, :action, :etype, :eid, CAST(:before AS jsonb), CAST(:after AS jsonb), :rid)"
        ),
        {
            "actor": actor_id,
            "action": action,
            "etype": entity_type,
            "eid": entity_id,
            "before": _json(before),
            "after": _json(after),
            "rid": request_id,
        },
    )
