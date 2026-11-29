"""Job handler and periodic-job registry. Handlers live in app/handlers/<area>.py:

    @handler("send_email")
    def send_email(session: Session, payload: dict, clock: Clock) -> None: ...

    @periodic("renewal_scheduler", every_seconds=300)
    def schedule_renewals(session: Session, payload: dict, clock: Clock) -> None: ...

A handler runs in its own transaction and must be idempotent: a job can run more than once
(retry after a crash, an expired lease). It raises to signal failure; the queue retries.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock

Handler = Callable[[Session, dict[str, Any], Clock], None]


@dataclass(frozen=True)
class Periodic:
    kind: str
    every_seconds: int


_handlers: dict[str, Handler] = {}
_periodic: dict[str, Periodic] = {}


def handler(kind: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        existing = _handlers.get(kind)
        if existing is not None and existing.__qualname__ != fn.__qualname__:
            raise ValueError(f"two handlers registered for job kind {kind!r}")
        _handlers[kind] = fn
        return fn

    return register


def periodic(kind: str, *, every_seconds: int) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        _periodic[kind] = Periodic(kind, every_seconds)
        return handler(kind)(fn)

    return register


def get_handler(kind: str) -> Handler | None:
    return _handlers.get(kind)


def periodic_jobs() -> list[Periodic]:
    return list(_periodic.values())
