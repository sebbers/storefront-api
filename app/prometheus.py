"""Prometheus metrics, served at GET /metrics when METRICS_ENABLED (the default).

Three kinds of series, all with low-cardinality labels:

- HTTP: `storefront_http_requests_total` and `storefront_http_request_duration_seconds` by
  method, route *template* (`/api/v1/catalog/products/{slug}`, never the raw path, so a
  crawler hitting a million slugs adds no series) and status code. Requests that match no
  route share the label `route="unmatched"`.
- Job queue: gauges computed by SQL at scrape time (`JobQueueCollector`), so they are true
  for the whole fleet no matter which instance is scraped: jobs queued / running / dead by
  kind, and the age of the oldest job that is due but still waiting (queue lag).
- Business: orders paid, revenue in cents, refunds, fed by event subscribers in
  app/handlers/metrics.py and applied only once the transaction commits.

Counters are per process (they reset on restart; Prometheus `rate()` / `increase()` handle
that). Under several worker processes per instance (gunicorn/uvicorn --workers) set
PROMETHEUS_MULTIPROC_DIR, as prometheus_client documents; with one process per container
(the Fly setup) nothing extra is needed.

Revenue counters are an operational signal ("did paid orders stop?"), not accounting: the
ledger and the admin metrics are the source of truth for money. Prometheus samples are floats;
integer cents are exact in them up to 2**53.

Where it is served. /metrics exposes business totals (revenue, refunds), so it never shares a
listener with the public API in production:

- ENV=prod: `prometheus_client`'s own HTTP server on INTERNAL_PORT (9091), started once per
  process by the API and by the worker (whose job handlers are where most orders become
  paid). Only the ports a Fly service declares are reachable from the internet; this one is
  reachable on the private network (6PN), which is where Fly's `[metrics]` scraper
  (`port = 9091, path = "/metrics"`) and any self-hosted Prometheus read it. The public app
  has no /metrics route at all, so `curl https://api.../metrics` is a 404.
- Elsewhere (dev, test): GET /metrics on the app, for local Prometheus and the tests.

In both cases the route is left out of the OpenAPI document: it is an ops endpoint, not part
of the contract the frontend is generated from.
"""

import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from opentelemetry.instrumentation.utils import suppress_instrumentation
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock

log = structlog.get_logger()

REGISTRY = CollectorRegistry(auto_describe=True)
UNMATCHED = "unmatched"

# ---------------------------------------------------------------- HTTP

# Seconds. Fine-grained below 100ms (most API calls), coarse above (checkout talks to Stripe).
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

HTTP_REQUESTS = Counter(
    "storefront_http_requests",
    "HTTP requests handled, by route template and status code.",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_LATENCY = Histogram(
    "storefront_http_request_duration_seconds",
    "Time to produce the response, by route template and status code.",
    ["method", "route", "status"],
    buckets=LATENCY_BUCKETS,
    registry=REGISTRY,
)

# Methods are a fixed set; anything else (a scanner sending BREW) shares one label value.
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


def route_template(request: Request) -> str:
    """The matched route's full path template, or "unmatched".

    Routing stores the matched route in the scope, which has happened by the time the response
    comes back out through this middleware. FastAPI keeps an included router's routes as they
    were declared, so `route.path_format` is relative to the router's prefix ("/catalog/
    products/{slug}" under "/api/v1"). Router prefixes here are static, so the prefix is the
    part of the request path in front of the suffix the route's own pattern matches."""
    route = request.scope.get("route")
    path_format = getattr(route, "path_format", None)
    regex = getattr(route, "path_regex", None)
    if not isinstance(path_format, str) or regex is None:
        return UNMATCHED
    path: str = request.scope.get("path", "")
    root = request.scope.get("root_path", "")
    if root and path.startswith(root):
        path = path[len(root) :]
    if regex.match(path):
        return path_format
    # The longest suffix the route matches; prefixes are whole segments.
    for i, ch in enumerate(path):
        if ch == "/" and i > 0 and regex.match(path[i:]):
            return path[:i] + path_format
    return UNMATCHED


def observe_request(method: str, route: str, status: int, seconds: float) -> None:
    labels = (method if method in _METHODS else "OTHER", route, str(status))
    HTTP_REQUESTS.labels(*labels).inc()
    HTTP_LATENCY.labels(*labels).observe(seconds)


async def metrics_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        # An unhandled error becomes a 500 further out; count it as one, then let it propagate.
        observe_request(request.method, route_template(request), 500, time.perf_counter() - started)
        raise
    observe_request(request.method, route_template(request), response.status_code, time.perf_counter() - started)
    return response


# ---------------------------------------------------------------- business

ORDERS_PAID = Counter(
    "storefront_orders_paid",
    "Orders that became paid, by order kind (checkout, renewal, invoice, redemption).",
    ["kind"],
    registry=REGISTRY,
)
REVENUE_CENTS = Counter(
    "storefront_revenue_cents",
    "Total of paid orders, in cents, by currency and order kind.",
    ["currency", "kind"],
    registry=REGISTRY,
)
REFUNDS = Counter(
    "storefront_refunds",
    "Refunds that succeeded, by currency.",
    ["currency"],
    registry=REGISTRY,
)
REFUNDED_CENTS = Counter(
    "storefront_refunded_cents",
    "Total of succeeded refunds, in cents, by currency.",
    ["currency"],
    registry=REGISTRY,
)
ORDERS_REFUNDED = Counter(
    "storefront_orders_refunded",
    "Orders that moved to refunded or partially refunded.",
    ["fully"],
    registry=REGISTRY,
)

# ---------------------------------------------------------------- job queue

SessionFactory = Callable[[], AbstractContextManager[Session]]

# One branch per status, so each can use its partial index (jobs_ready_idx for queued,
# jobs_lease_idx for running) instead of scanning every succeeded job ever run.
_QUEUE_COUNTS = text(
    """
    SELECT kind, 'queued' AS status, count(*) AS n FROM jobs WHERE status = 'queued' GROUP BY kind
    UNION ALL
    SELECT kind, 'running', count(*) FROM jobs WHERE status = 'running' GROUP BY kind
    UNION ALL
    SELECT kind, 'dead', count(*) FROM jobs WHERE status = 'dead' GROUP BY kind
    """
)
# Lag: how long the oldest *due* job has been waiting. Jobs scheduled for later (dunning
# retries in three days) are not late, so they don't count.
_QUEUE_LAG = text(
    """
    SELECT kind, extract(epoch FROM (CAST(:now AS timestamptz) - min(run_at)))::float8 AS age
      FROM jobs
     WHERE status = 'queued' AND run_at <= :now
     GROUP BY kind
    """
)
QUEUE_STATUSES = ("queued", "running", "dead")


def _default_sessions() -> AbstractContextManager[Session]:
    from app.db import new_session

    return new_session()


class JobQueueCollector(Collector):
    """Queue gauges read from Postgres on every scrape. A failed read never fails the scrape:
    it reports `storefront_jobs_scrape_error 1` and no queue series."""

    def __init__(self, sessions: SessionFactory = _default_sessions, clock: Clock | None = None):
        self._sessions = sessions
        self._clock = clock or SystemClock()

    def read(self) -> tuple[list[tuple[str, str, int]], list[tuple[str, float]]]:
        # Scrapes every 15s would otherwise fill the trace backend with orphan SQL spans.
        with suppress_instrumentation(), self._sessions() as session:
            # A scrape must never hang on a locked or slow table.
            session.execute(text("SET LOCAL statement_timeout = '2s'"))
            counts = [(r.kind, r.status, int(r.n)) for r in session.execute(_QUEUE_COUNTS)]
            lag = [(r.kind, max(float(r.age), 0.0)) for r in session.execute(_QUEUE_LAG, {"now": self._clock.now()})]
        # Read-only: closing the session returns the connection and rolls the transaction back.
        return counts, lag

    def collect(self) -> Iterator[Any]:
        error = GaugeMetricFamily(
            "storefront_jobs_scrape_error", "1 if the job queue could not be read during this scrape."
        )
        try:
            counts, lag = self.read()
        except Exception as exc:
            log.warning("metrics.job_queue_unreadable", error=repr(exc))
            error.add_metric([], 1)
            yield error
            return
        error.add_metric([], 0)
        yield error

        jobs = GaugeMetricFamily("storefront_jobs", "Jobs in the queue by kind and status.", labels=["kind", "status"])
        for kind, status, n in sorted(counts):
            jobs.add_metric([kind, status], n)
        yield jobs

        oldest = GaugeMetricFamily(
            "storefront_jobs_oldest_queued_age_seconds",
            "Seconds the oldest due, still-queued job of each kind has been waiting.",
            labels=["kind"],
        )
        for kind, age in sorted(lag):
            oldest.add_metric([kind], age)
        yield oldest

    def describe(self) -> Iterable[Any]:
        # Describing would run the SQL at registration time; an empty description skips that.
        return []


JOB_QUEUE = JobQueueCollector()
REGISTRY.register(JOB_QUEUE)


# ---------------------------------------------------------------- wiring


def render(registry: CollectorRegistry = REGISTRY) -> bytes:
    return generate_latest(registry)


# Private-network scrape port in production. (A setting would be nicer; config.py belongs to
# the integrator, so it is a constant until then.)
INTERNAL_PORT = 9091
INTERNAL_ADDR = "::"  # all interfaces, IPv6 included: Fly's private network is IPv6

_internal_lock = threading.Lock()
_internal_started = False


def serve_internal(port: int = INTERNAL_PORT, addr: str = INTERNAL_ADDR) -> bool:
    """Serve REGISTRY on a separate listener (prometheus_client's threaded HTTP server). Once
    per process: create_app may run more than once. Returns True if this call started it."""
    global _internal_started
    with _internal_lock:
        if _internal_started:
            return False
        start_http_server(port, addr=addr, registry=REGISTRY)
        _internal_started = True
    log.info("metrics.internal_listener", port=port, addr=addr)
    return True


def install(app: FastAPI, *, env: str) -> None:
    """Count every request; expose the registry (see the module docstring for where)."""
    app.middleware("http")(metrics_middleware)
    if env == "prod":
        serve_internal()
        return

    @app.get("/metrics", tags=["ops"], operation_id="getMetrics", response_class=Response, include_in_schema=False)
    def metrics() -> Response:
        """Prometheus scrape endpoint (dev and test only; production serves it privately)."""
        return Response(render(), media_type=CONTENT_TYPE_LATEST)
