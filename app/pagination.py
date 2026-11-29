"""Keyset pagination: `?after=<cursor>&limit=50`. The cursor encodes the last row's sort key,
so page N costs the same as page 1 (no OFFSET scan)."""

import base64
import json
from typing import Any

from app.errors import AppError

MAX_LIMIT = 100


def encode_cursor(*values: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, default=str).encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> list[Any] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc
    if not isinstance(values, list):
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after")
    return values


def clamp_limit(limit: int | None, default: int = 50) -> int:
    return max(1, min(limit or default, MAX_LIMIT))
