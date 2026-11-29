"""The worker process: `python -m app.jobs.worker`.

Loop: enqueue due periodic jobs (deduped per time bucket, so N workers enqueue each once),
claim a job, run its handler in its own transaction, complete or fail it. SIGTERM finishes the
current job and exits.
"""

import os
import signal
import socket
import time
import traceback

import structlog

from app import observability
from app.clock import Clock, SystemClock
from app.config import Settings, get_settings
from app.db import get_engine, new_session
from app.jobs import queue
from app.jobs.registry import get_handler, periodic_jobs
from app.log import configure_logging
from app.plugins import load_handlers

log = structlog.get_logger()


def enqueue_periodic(clock: Clock) -> None:
    now = clock.now()
    with new_session() as session:
        for p in periodic_jobs():
            bucket = int(now.timestamp()) // p.every_seconds
            queue.enqueue(session, p.kind, {"bucket": bucket}, dedupe_key=f"periodic:{p.kind}:{bucket}")
        session.commit()


def run_one(worker_id: str, clock: Clock, *, lease_seconds: int = 60) -> bool:
    """Claim and run at most one job. Returns False when there was nothing to do."""
    with new_session() as session:
        jobs = queue.claim(session, worker_id, now=clock.now(), lease_seconds=lease_seconds)
        if not jobs:
            return False
        job = jobs[0]
        structlog.contextvars.bind_contextvars(job_id=job.id, job_kind=job.kind)
        fn = get_handler(job.kind)
        # One span per run (a no-op handle when tracing is off). The handler's SQL spans nest
        # under it, and log lines inside carry its trace_id.
        with observability.job_span(job.kind, job_id=job.id, attempts=job.attempts) as span:
            try:
                if fn is None:
                    raise LookupError(f"no handler registered for job kind {job.kind!r}")
                fn(session, job.payload, clock)
                if not queue.complete(session, job.id, worker_id, now=clock.now()):
                    log.warning("job.lease_lost")
                    span.outcome("lease_lost")
                else:
                    span.outcome("succeeded")
                session.commit()
                log.info("job.succeeded", attempts=job.attempts)
            except Exception as exc:
                session.rollback()
                status = queue.fail(session, job.id, worker_id, f"{exc!r}\n{traceback.format_exc()}", now=clock.now())
                session.commit()
                span.outcome("failed", status=status, error=exc)
                log.warning("job.failed", status=status, error=repr(exc))
            finally:
                structlog.contextvars.unbind_contextvars("job_id", "job_kind")
        return True


def serve_metrics(settings: Settings) -> bool:
    """In prod, the worker's counters on the private metrics port too: most orders become paid
    in webhook jobs, so this is where the business counters move. (Dev runs the API and the
    worker on one machine, where they would fight over the port; there the API's /metrics is
    enough.)"""
    if not (settings.metrics_enabled and settings.env == "prod"):
        return False
    from app import prometheus

    return prometheus.serve_internal()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    tracing = observability.setup_tracing(settings, service_name="storefront-worker", engine=get_engine())
    serve_metrics(settings)
    load_handlers()
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    clock = SystemClock()
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True
        log.info("worker.stopping")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("worker.started", worker_id=worker_id)
    last_periodic = 0.0
    while not stopping:
        if time.monotonic() - last_periodic >= 15:
            enqueue_periodic(clock)
            last_periodic = time.monotonic()
        if not run_one(worker_id, clock):
            time.sleep(1)
    log.info("worker.stopped")
    if tracing is not None:
        tracing.shutdown()  # flush the last spans before the process exits


if __name__ == "__main__":
    main()
