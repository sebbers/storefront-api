"""Many first requests from one visitor at the same moment record exactly one assignment."""

import threading
from datetime import UTC, datetime

from sqlalchemy import text

from app.db import new_session, transaction
from app.services import experiments as service
from app.services.experiments import AssignmentResult

THREADS = 8
NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)


def test_one_assignment_per_visitor_under_concurrent_requests(committed_db: None) -> None:
    with transaction() as s:
        x = service.create(
            s,
            key="race",
            description="",
            variants=[{"key": "control", "weight": 50}, {"key": "treatment", "weight": 50}],
            actor_id=None,
        )
        service.transition(s, x.id, "start", actor_id=None, now=NOW)

    visitor = "visitor-race-0000000000"
    barrier = threading.Barrier(THREADS)
    results: list[AssignmentResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        session = new_session()
        try:
            # Open the transaction (and its connection) before the barrier, so every INSERT
            # really runs at the same moment.
            session.execute(text("SELECT 1"))
            barrier.wait(timeout=10)
            result = service.assign(session, key="race", visitor_id=visitor, user_id=None, now=NOW)
            with lock:
                results.append(result)
        except BaseException as exc:
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert len(results) == THREADS
    assert len({r.variant for r in results}) == 1
    with new_session() as s:
        rows = s.execute(
            text("SELECT count(*) FROM experiment_assignments WHERE visitor_id = :v"), {"v": visitor}
        ).scalar_one()
    assert rows == 1
