"""C10 under concurrency: two admins adding overlapping rates at the same moment. The exclusion
constraint holds across transactions: one wins, the other gets 409 tax_rate_overlap."""

import threading
from collections.abc import Callable
from datetime import date
from typing import Any

from sqlalchemy import text

from app.db import new_session, transaction
from app.errors import Conflict
from app.schemas.tax import TaxRateCreate
from app.services import tax as service
from tests.conftest import truncate_all

ROUNDS = 20


def race(*jobs: Callable[[Any], Any]) -> list[Any]:
    barrier = threading.Barrier(len(jobs))
    results: list[Any] = [None] * len(jobs)

    def run(i: int, job: Callable[[Any], Any]) -> None:
        session = new_session()
        try:
            barrier.wait(timeout=10)
            results[i] = job(session)
        except Exception as exc:
            session.rollback()
            results[i] = exc
        finally:
            session.close()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def rate(start: date, end: date | None, bps: int) -> TaxRateCreate:
    return TaxRateCreate(region="CA", jurisdiction="California", rate_bps=bps, effective_from=start, effective_to=end)


def test_c10_concurrent_overlapping_creates_one_wins(committed_db: None) -> None:
    # Repeated: when both inserts are in flight at once, Postgres sometimes breaks the wait cycle
    # with a deadlock instead of an exclusion violation; the service must still answer 409.
    for _ in range(ROUNDS):
        truncate_all()
        a, b = race(
            lambda s: service.create_rate(s, rate(date(2026, 1, 1), None, 725), actor_id=None),
            lambda s: service.create_rate(s, rate(date(2026, 6, 1), date(2027, 1, 1), 750), actor_id=None),
        )
        outcomes = sorted(type(r).__name__ for r in (a, b))
        assert outcomes == ["Conflict", "TaxRateOut"], (a, b)
        loser = a if isinstance(a, Conflict) else b
        assert isinstance(loser, Conflict) and loser.code == "tax_rate_overlap"
        with transaction() as s:
            assert s.execute(text("SELECT count(*) FROM tax_rates")).scalar_one() == 1
            created = s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'tax_rate.created'"))
            assert created.scalar_one() == 1


def test_c10_concurrent_adjacent_creates_both_succeed(committed_db: None) -> None:
    a, b = race(
        lambda s: service.create_rate(s, rate(date(2026, 1, 1), date(2026, 7, 1), 725), actor_id=None),
        lambda s: service.create_rate(s, rate(date(2026, 7, 1), None, 750), actor_id=None),
    )
    assert not isinstance(a, Exception) and not isinstance(b, Exception), (a, b)
    with transaction() as s:
        assert s.execute(text("SELECT count(*) FROM tax_rates")).scalar_one() == 2
