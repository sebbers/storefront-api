"""The current time, injectable. Code that depends on "now" takes a Clock so tests can jump
forward (renewals, token expiry, lockouts) without sleeping."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Protocol

from fastapi import Depends


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FrozenClock:
    """Test clock: stays put until advanced."""

    def __init__(self, at: datetime):
        self._now = at

    def now(self) -> datetime:
        return self._now

    def advance(self, **delta: float) -> None:
        self._now += timedelta(**delta)


_system = SystemClock()


def get_clock() -> Clock:
    return _system


ClockDep = Annotated[Clock, Depends(get_clock)]
