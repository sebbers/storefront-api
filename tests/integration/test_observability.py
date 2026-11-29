"""Tracing: nothing installed when OTEL_EXPORTER_OTLP_ENDPOINT is unset; request, SQL, httpx
and job spans (in one trace) plus trace ids on log lines when it is set. Spans go to an
in-memory exporter here."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
import pytest
import structlog
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import text

from app import observability
from app.clock import SystemClock
from app.config import Settings, get_settings
from app.db import get_engine, new_session
from app.jobs import queue, worker
from app.jobs.registry import handler
from app.log import configure_logging
from app.main import create_app


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    exp = InMemorySpanExporter()
    tracing = observability.setup_tracing(
        get_settings(), service_name="storefront-test", engine=get_engine(), exporter=exp, set_global=False
    )
    assert tracing is not None
    try:
        yield exp
    finally:
        tracing.shutdown()


def sql_hooks() -> int:
    return len(get_engine().dispatch.before_cursor_execute)


def by_name(spans: tuple[ReadableSpan, ...] | list[ReadableSpan], prefix: str) -> list[ReadableSpan]:
    return [s for s in spans if s.name.startswith(prefix)]


# ---------------------------------------------------------------- off


def test_tracing_off_installs_nothing() -> None:
    processors_before = list(structlog.get_config()["processors"])
    hooks_before = sql_hooks()
    settings = Settings(otel_exporter_otlp_endpoint="")
    assert observability.setup_tracing(settings, service_name="x", engine=get_engine()) is None
    assert observability.current() is None
    assert sql_hooks() == hooks_before
    assert not HTTPXClientInstrumentor().is_instrumented_by_opentelemetry
    assert structlog.get_config()["processors"] == processors_before
    assert observability.fastapi_telemetry(None) == {"tracing": False, "metrics": False, "logs": False}


def test_whitespace_endpoint_counts_as_unset() -> None:
    assert not observability.enabled(Settings(otel_exporter_otlp_endpoint="  "))
    assert observability.enabled(Settings(otel_exporter_otlp_endpoint="http://collector:4318"))


def test_job_span_off_is_a_shared_noop() -> None:
    with observability.job_span("send_email", job_id=1, attempts=1) as span:
        span.outcome("succeeded")  # does nothing, raises nothing
    with observability.job_span("other", job_id=2, attempts=3) as again:
        assert again is span


def test_app_without_tracing_has_no_request_spans(client: TestClient) -> None:
    # Native FastAPI telemetry is explicitly disabled when tracing is off.
    assert client.app._telemetry["tracing"] is False  # type: ignore[attr-defined]
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize(
    ("endpoint", "url"),
    [
        ("http://collector:4318", "http://collector:4318/v1/traces"),
        ("http://collector:4318/", "http://collector:4318/v1/traces"),
        ("https://otlp.example.com/v1/traces", "https://otlp.example.com/v1/traces"),
    ],
)
def test_otlp_traces_url(endpoint: str, url: str) -> None:
    assert observability.otlp_traces_url(endpoint) == url


def test_endpoint_set_wires_the_otlp_http_exporter() -> None:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    settings = Settings(otel_exporter_otlp_endpoint="http://collector.internal:4318")
    hooks_before = sql_hooks()
    tracing = observability.setup_tracing(
        settings, service_name="storefront-api", engine=get_engine(), set_global=False
    )
    assert tracing is not None
    try:
        processors = tracing.provider._active_span_processor._span_processors
        exporters = [p.span_exporter for p in processors]  # type: ignore[attr-defined]
        assert len(exporters) == 1 and isinstance(exporters[0], OTLPSpanExporter)
        assert exporters[0]._endpoint == "http://collector.internal:4318/v1/traces"
        assert tracing.provider.resource.attributes["service.name"] == "storefront-api"
        assert sql_hooks() == hooks_before + 1
        assert HTTPXClientInstrumentor().is_instrumented_by_opentelemetry
        # Calling again (create_app runs per test app) reuses the same provider.
        assert observability.setup_tracing(settings, service_name="storefront-api", set_global=False) is tracing
    finally:
        tracing.shutdown()
    assert observability.current() is None
    assert sql_hooks() == hooks_before
    assert not HTTPXClientInstrumentor().is_instrumented_by_opentelemetry


# ---------------------------------------------------------------- on


def test_request_span_with_sql_children(exporter: InMemorySpanExporter) -> None:
    tracing = observability.current()
    assert tracing is not None
    app = create_app()
    assert app._telemetry["tracer_provider"] is tracing.provider  # type: ignore[attr-defined]
    with TestClient(app) as c:
        assert c.get("/api/v1/catalog/products/no-such-product").status_code == 404
        c.get("/healthz")
        c.get("/metrics")
    spans = exporter.get_finished_spans()
    servers = [s for s in spans if s.kind == trace.SpanKind.SERVER]
    assert [s.name for s in servers] == ["GET /api/v1/catalog/products/{slug}"]
    server = servers[0]
    assert server.attributes is not None
    assert server.attributes.get("http.route") == "/api/v1/catalog/products/{slug}"
    sql = [s for s in spans if s.attributes and "db.query.text" in s.attributes]
    assert sql, [s.name for s in spans]
    # The /metrics scrape's own queue queries are not traced (suppressed), so every SQL span
    # here belongs to the product request.
    assert server.context is not None
    for s in sql:
        assert s.context is not None and s.context.trace_id == server.context.trace_id
        assert s.attributes is not None and s.attributes["db.system.name"] == "postgresql"
    # Statement text with placeholders, never the bound values.
    texts = " ".join(str(s.attributes["db.query.text"]) for s in sql if s.attributes)
    assert "no-such-product" not in texts


def test_sql_errors_mark_the_span(exporter: InMemorySpanExporter) -> None:
    tracing = observability.current()
    assert tracing is not None
    with (
        tracing.tracer.start_as_current_span("work"),
        new_session() as s,
        pytest.raises(Exception, match="no_such_table"),
    ):
        s.execute(text("SELECT * FROM no_such_table"))
    failed = [
        x
        for x in exporter.get_finished_spans()
        if x.attributes and "no_such_table" in str(x.attributes.get("db.query.text"))
    ]
    assert len(failed) == 1
    assert failed[0].status.status_code == StatusCode.ERROR
    assert failed[0].name.startswith("SELECT")


@pytest.fixture
def local_server() -> Iterator[tuple[str, dict[str, str | None]]]:
    """A real HTTP server on localhost that records the traceparent header it receives."""
    seen: dict[str, str | None] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen["traceparent"] = self.headers.get("traceparent")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def test_httpx_calls_are_traced_and_propagate_context(
    exporter: InMemorySpanExporter, local_server: tuple[str, dict[str, str | None]]
) -> None:
    url, seen = local_server
    tracing = observability.current()
    assert tracing is not None
    with tracing.tracer.start_as_current_span("outer") as outer, httpx.Client() as h:
        assert h.get(f"{url}/lookup").status_code == 200
    client_spans = [s for s in exporter.get_finished_spans() if s.kind == trace.SpanKind.CLIENT and s.name == "GET"]
    assert len(client_spans) == 1
    trace_hex = format(outer.get_span_context().trace_id, "032x")
    assert seen["traceparent"] is not None and trace_hex in seen["traceparent"]


def test_log_lines_carry_trace_and_span_ids(exporter: InMemorySpanExporter) -> None:
    assert observability.add_trace_context in structlog.get_config()["processors"]
    tracing = observability.current()
    assert tracing is not None
    with tracing.tracer.start_as_current_span("work") as span:
        event = observability.add_trace_context(None, "info", {"event": "x"})
        ctx = span.get_span_context()
    assert event["trace_id"] == format(ctx.trace_id, "032x")
    assert event["span_id"] == format(ctx.span_id, "016x")
    # Outside any span: nothing added.
    assert "trace_id" not in observability.add_trace_context(None, "info", {"event": "y"})


def test_log_processor_survives_logging_reconfiguration(exporter: InMemorySpanExporter) -> None:
    create_app()  # configure_logging resets the processor list; setup_tracing re-adds ours
    processors = structlog.get_config()["processors"]
    assert processors.count(observability.add_trace_context) == 1


def test_shutdown_removes_the_log_processor() -> None:
    exp = InMemorySpanExporter()
    tracing = observability.setup_tracing(get_settings(), service_name="t", exporter=exp, set_global=False)
    assert tracing is not None
    tracing.shutdown()
    assert observability.add_trace_context not in structlog.get_config()["processors"]


# ---------------------------------------------------------------- worker


@handler("test_observability_ok")
def _ok(session: Any, payload: dict[str, Any], clock: Any) -> None:
    session.execute(text("SELECT 1"))


@handler("test_observability_fail")
def _fail(session: Any, payload: dict[str, Any], clock: Any) -> None:
    raise ValueError("handler broke")


def _enqueue(kind: str) -> int:
    with new_session() as s:
        job_id = queue.enqueue(s, kind, {})
        s.commit()
    assert job_id is not None
    return job_id


def test_one_span_per_job_with_kind_attempts_and_outcome(committed_db: None, exporter: InMemorySpanExporter) -> None:
    job_id = _enqueue("test_observability_ok")
    assert worker.run_one("w-test", SystemClock())
    spans = exporter.get_finished_spans()
    jobs = by_name(spans, "job ")
    assert [s.name for s in jobs] == ["job test_observability_ok"]
    span = jobs[0]
    assert span.kind == trace.SpanKind.CONSUMER
    assert span.attributes is not None
    assert span.attributes["job.kind"] == "test_observability_ok"
    assert span.attributes["job.id"] == job_id
    assert span.attributes["job.attempts"] == 1
    assert span.attributes["job.outcome"] == "succeeded"
    assert span.status.status_code != StatusCode.ERROR
    # The handler's SQL is inside the job's trace.
    assert span.context is not None
    children = [s for s in spans if s.parent is not None and s.parent.span_id == span.context.span_id]
    assert children


def test_failed_job_span_records_error(committed_db: None, exporter: InMemorySpanExporter) -> None:
    _enqueue("test_observability_fail")
    assert worker.run_one("w-test", SystemClock())
    span = by_name(exporter.get_finished_spans(), "job ")[0]
    assert span.attributes is not None
    assert span.attributes["job.outcome"] == "failed"
    assert span.attributes["job.status"] == "queued"  # will retry
    assert span.status.status_code == StatusCode.ERROR
    assert any(e.name == "exception" for e in span.events)


def test_worker_without_tracing_runs_jobs_normally(committed_db: None) -> None:
    assert observability.current() is None
    job_id = _enqueue("test_observability_ok")
    assert worker.run_one("w-test", SystemClock())
    with new_session() as s:
        assert s.execute(text("SELECT status FROM jobs WHERE id = :id"), {"id": job_id}).scalar_one() == "succeeded"


# ---------------------------------------------------------------- no orphan traces


def test_sql_outside_any_span_is_not_traced(exporter: InMemorySpanExporter) -> None:
    with new_session() as s:
        s.execute(text("SELECT 1"))
    assert exporter.get_finished_spans() == ()
    tracing = observability.current()
    assert tracing is not None
    with tracing.tracer.start_as_current_span("work"), new_session() as s:
        s.execute(text("SELECT 1"))
    assert len(by_name(exporter.get_finished_spans(), "SELECT")) == 1


def test_idle_worker_poll_and_periodic_enqueue_make_no_traces(
    committed_db: None, exporter: InMemorySpanExporter
) -> None:
    """Regression: every claim poll (once a second on an idle worker) and every periodic
    enqueue (every 15 s) was a parentless one-span trace."""
    clock = SystemClock()
    assert not worker.run_one("w-idle", clock)
    worker.enqueue_periodic(clock)
    assert exporter.get_finished_spans() == ()


def test_readyz_probe_makes_no_traces(exporter: InMemorySpanExporter) -> None:
    """The server span is excluded for /readyz; its SQL must not become orphan traces either."""
    with TestClient(create_app()) as c:
        assert c.get("/readyz").status_code == 200
    assert exporter.get_finished_spans() == ()


# ---------------------------------------------------------------- logs from cached loggers


@pytest.fixture
def json_logging() -> Iterator[None]:
    saved = structlog.get_config()
    configure_logging("INFO", json=True)
    try:
        yield
    finally:
        structlog.configure(
            processors=saved["processors"],
            wrapper_class=saved["wrapper_class"],
            cache_logger_on_first_use=saved["cache_logger_on_first_use"],
        )


def test_logger_used_before_setup_still_gets_trace_ids(
    committed_db: None, json_logging: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: loggers are cached on first use, so a module-level logger that logged before
    setup_tracing kept the processor list without add_trace_context. Here the worker's own
    module logger (a fresh one, as at process start) logs first, then runs a job under tracing."""
    log = structlog.get_logger()
    monkeypatch.setattr(worker, "log", log)
    log.info("worker.started")  # caches the logger's processor chain, before tracing exists
    exp = InMemorySpanExporter()
    tracing = observability.setup_tracing(
        get_settings(), service_name="storefront-worker", engine=get_engine(), exporter=exp, set_global=False
    )
    assert tracing is not None
    try:
        _enqueue("test_observability_ok")
        assert worker.run_one("w-test", SystemClock())
    finally:
        tracing.shutdown()
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    succeeded = [line for line in lines if line["event"] == "job.succeeded"]
    assert len(succeeded) == 1
    span = by_name(exp.get_finished_spans(), "job ")[0]
    assert span.context is not None
    assert succeeded[0]["trace_id"] == format(span.context.trace_id, "032x")
    assert succeeded[0]["span_id"] == format(span.context.span_id, "016x")
    started = [line for line in lines if line["event"] == "worker.started"]
    assert started and "trace_id" not in started[0]
