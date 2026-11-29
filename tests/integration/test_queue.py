from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.jobs import queue

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


def status(db: Session, job_id: int) -> str:
    return str(db.execute(text("SELECT status FROM jobs WHERE id = :id"), {"id": job_id}).scalar_one())


def test_dedupe_key_enqueues_once(db: Session) -> None:
    first = queue.enqueue(db, "x", {"a": 1}, dedupe_key="k1")
    second = queue.enqueue(db, "x", {"a": 2}, dedupe_key="k1")
    assert first is not None and second is None


def test_claim_complete(db: Session) -> None:
    job_id = queue.enqueue(db, "x", run_at=NOW - timedelta(seconds=1))
    assert job_id is not None
    (job,) = queue.claim(db, "w1", now=NOW)
    assert job.id == job_id and job.attempts == 1
    assert queue.claim(db, "w2", now=NOW) == []  # leased
    assert queue.complete(db, job_id, "w1", now=NOW)
    assert status(db, job_id) == "succeeded"


def test_future_jobs_wait(db: Session) -> None:
    queue.enqueue(db, "x", run_at=NOW + timedelta(minutes=5))
    assert queue.claim(db, "w1", now=NOW) == []


def test_expired_lease_is_reclaimed_and_old_worker_cannot_complete(db: Session) -> None:
    job_id = queue.enqueue(db, "x", run_at=NOW)
    assert job_id is not None
    queue.claim(db, "w1", now=NOW, lease_seconds=30)
    later = NOW + timedelta(seconds=31)
    (job,) = queue.claim(db, "w2", now=later)
    assert job.id == job_id and job.attempts == 2
    assert not queue.complete(db, job_id, "w1", now=later)  # w1 lost the lease
    assert queue.complete(db, job_id, "w2", now=later)


def test_fail_retries_with_backoff_then_dies(db: Session) -> None:
    job_id = queue.enqueue(db, "x", run_at=NOW, max_attempts=2)
    assert job_id is not None
    queue.claim(db, "w", now=NOW)
    assert queue.fail(db, job_id, "w", "boom", now=NOW) == "queued"
    run_at = db.execute(text("SELECT run_at FROM jobs WHERE id = :id"), {"id": job_id}).scalar_one()
    assert run_at == NOW + timedelta(seconds=30)
    queue.claim(db, "w", now=run_at)
    assert queue.fail(db, job_id, "w", "boom again", now=run_at) == "dead"
    assert queue.retry_dead(db, job_id)
    assert status(db, job_id) == "queued"


def test_backoff_caps() -> None:
    assert queue.backoff(1) == timedelta(seconds=30)
    assert queue.backoff(3) == timedelta(minutes=8)
    assert queue.backoff(20) == timedelta(hours=6)
