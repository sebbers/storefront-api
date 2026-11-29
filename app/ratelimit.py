"""Fixed-window rate limits per client IP, in process memory. Good enough for one API
instance; behind several instances this would move to Postgres or a shared cache.

    @router.post("/auth/register", dependencies=[rate_limit("register", 5, 60)])
"""

import threading
import time
from collections import defaultdict
from typing import Any

from fastapi import Depends, Request

from app.errors import AppError

_lock = threading.Lock()
_hits: dict[tuple[str, str, int], int] = defaultdict(int)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("fly-client-ip") or request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


def rate_limit(name: str, limit: int, window_seconds: int) -> Any:
    def check(request: Request) -> None:
        window = int(time.time()) // window_seconds
        key = (name, client_ip(request), window)
        with _lock:
            _hits[key] += 1
            count = _hits[key]
            if len(_hits) > 50_000:
                for k in [k for k in _hits if k[2] < window]:
                    del _hits[k]
        if count > limit:
            raise AppError("rate_limited", "Too many requests, try again shortly", status=429)

    return Depends(check)


def reset() -> None:
    with _lock:
        _hits.clear()
