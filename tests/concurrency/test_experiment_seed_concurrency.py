"""Several admins (or deploy scripts) seeding the pricing_page experiment at the same moment
end with one experiment, started once, with one create and one start in the audit log."""

import threading
from datetime import UTC, datetime

from sqlalchemy import text

from app.db import new_session
from app.services import experiments as service

THREADS = 6
NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)


def test_concurrent_seeds_create_and_start_once(committed_db: None) -> None:
    barrier = threading.Barrier(THREADS)
    outcomes: list[tuple[int, bool, bool, str]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        session = new_session()
        try:
            session.execute(text("SELECT 1"))
            barrier.wait(timeout=10)
            x, created, started = service.seed_pricing_page(session, actor_id=None, now=NOW)
            with lock:
                outcomes.append((x.id, created, started, x.status))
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
    assert len(outcomes) == THREADS
    assert len({o[0] for o in outcomes}) == 1
    assert sum(o[1] for o in outcomes) == 1
    assert sum(o[2] for o in outcomes) == 1
    assert {o[3] for o in outcomes} == {"running"}
    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM experiments")).scalar_one() == 1
        actions = s.execute(text("SELECT action FROM audit_log ORDER BY action")).scalars().all()
    assert actions == ["experiment.create", "experiment.start"]
