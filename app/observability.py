"""OpenTelemetry tracing: on only when OTEL_EXPORTER_OTLP_ENDPOINT is set.

When it is set, `setup_tracing` builds a TracerProvider that batches spans to the OTLP/HTTP
exporter (`<endpoint>/v1/traces`) and instruments:

- FastAPI: one server span per request, named by route template (FastAPI's native
  telemetry, configured by `fastapi_telemetry`; health, readiness and /metrics excluded),
- SQLAlchemy: one client span per statement on the app's engine, children of the request or
  job span (`trace_engine`: our own engine-event hooks; the contrib instrumentation doesn't
  support SQLAlchemy 2.1). Statements outside any span (the idle worker's claim poll, the
  periodic enqueue, /readyz) are not traced: they would each be an orphan one-span trace.
  The span carries the SQL text with its placeholders, never the bound values, so no
  customer data lands in the trace backend,
- httpx: outgoing calls (tax service, email API, OAuth), with W3C trace context propagated,
- the worker: one span per job (`job_span`), with the job kind, id, attempts and outcome,
- structlog: every log line written inside a span carries `trace_id` and `span_id`, so a
  log search jumps straight to the trace.

When it is not set, nothing is installed: no provider, no instrumentation wrappers, no extra
log processor, and `job_span` hands back a shared null context. Zero overhead, not a no-op
SDK doing work and throwing it away.
"""

from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import structlog
from fastapi.telemetry import TelemetryConfig
from opentelemetry import trace
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Status, StatusCode
from sqlalchemy import Engine, event

from app.config import Settings

# Requests that would only add noise: load balancer probes and Prometheus scrapes.
EXCLUDED_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})


@dataclass
class Tracing:
    """What `setup_tracing` installed, so it can be undone (tests) or flushed (shutdown)."""

    provider: TracerProvider
    tracer: trace.Tracer
    _undo: list[Any] = field(default_factory=list)

    def shutdown(self) -> None:
        """Remove every hook this installed and flush pending spans."""
        global _current
        for undo in reversed(self._undo):
            undo()
        self._undo.clear()
        self.provider.shutdown()
        if _current is self:
            _current = None


_current: Tracing | None = None


def current() -> Tracing | None:
    return _current


def enabled(settings: Settings) -> bool:
    return bool(settings.otel_exporter_otlp_endpoint.strip())


def otlp_traces_url(endpoint: str) -> str:
    """OTEL_EXPORTER_OTLP_ENDPOINT is the collector's base URL; the HTTP exporter posts traces to
    <base>/v1/traces (the same rule the SDK applies to the environment variable)."""
    base = endpoint.strip().rstrip("/")
    return base if base.endswith("/v1/traces") else f"{base}/v1/traces"


def setup_tracing(
    settings: Settings,
    *,
    service_name: str,
    engine: Engine | None = None,
    exporter: SpanExporter | None = None,
    set_global: bool = True,
) -> Tracing | None:
    """Install tracing if an OTLP endpoint is configured (or, in tests, an exporter is passed).
    Returns None, having touched nothing, when tracing is off."""
    global _current
    if _current is not None:  # one provider per process; create_app may run more than once
        _install_log_processor()  # configure_logging may have run again and reset processors
        return _current
    if exporter is None and not enabled(settings):
        return None

    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    provider = TracerProvider(
        resource=Resource.create({SERVICE_NAME: service_name, "deployment.environment": settings.env})
    )
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_traces_url(settings.otel_exporter_otlp_endpoint)))
        )
    else:
        # Tests read spans synchronously, so no background batching.
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    if set_global:
        trace.set_tracer_provider(provider)

    tracing = Tracing(provider=provider, tracer=provider.get_tracer("storefront"))
    if engine is not None:
        tracing._undo.append(trace_engine(engine, provider.get_tracer("storefront.sql")))
    httpx = HTTPXClientInstrumentor()
    httpx.instrument(tracer_provider=provider)
    tracing._undo.append(httpx.uninstrument)
    _install_log_processor()
    tracing._undo.append(_remove_log_processor)
    _current = tracing
    return tracing


def _excluded(scope: MutableMapping[str, Any]) -> bool:
    return scope.get("path") in EXCLUDED_PATHS


def fastapi_telemetry(tracing: Tracing | None) -> TelemetryConfig:
    """FastAPI's built-in OpenTelemetry support, for `FastAPI(telemetry=...)`. With tracing off
    every part is disabled explicitly, so a provider some library sets globally can't turn it
    on behind our back. Metrics stay with Prometheus (app/prometheus.py) and logs with
    structlog; dependency/serialization operation spans are left out to keep traces readable."""
    if tracing is None:
        return {"tracing": False, "metrics": False, "logs": False}
    return {
        "tracer_provider": tracing.provider,
        "tracing": True,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "exclude": _excluded,
    }


# ---------------------------------------------------------------- SQL

_SPAN_ATTR = "_otel_span"


def _operation(statement: str) -> str:
    words = statement.lstrip().split(None, 1)
    return words[0].upper() if words else "SQL"


def trace_engine(engine: Engine, tracer: trace.Tracer) -> Callable[[], None]:
    """A CLIENT span around every statement the engine runs. Returns the function that removes
    the hooks again."""
    database = engine.url.database or ""

    def before(_conn: Any, _cursor: Any, statement: str, _params: Any, context: Any, _many: bool) -> None:
        if not is_instrumentation_enabled():  # inside suppress_instrumentation()
            return
        # Only as a child of a request or job span. Without a parent, each statement would be
        # a one-span trace of its own: the idle worker's claim poll every second, the periodic
        # enqueue, /readyz probes, pool pings. Thousands of orphan traces a day, no answers.
        if not trace.get_current_span().is_recording():
            return
        operation = _operation(statement)
        span = tracer.start_span(
            f"{operation} {database}".strip(),
            kind=trace.SpanKind.CLIENT,
            attributes={
                "db.system.name": "postgresql",
                "db.namespace": database,
                "db.operation.name": operation,
                "db.query.text": statement,
            },
        )
        setattr(context, _SPAN_ATTR, span)

    def after(_conn: Any, _cursor: Any, _statement: str, _params: Any, context: Any, _many: bool) -> None:
        span = getattr(context, _SPAN_ATTR, None)
        if span is not None:
            span.end()
            setattr(context, _SPAN_ATTR, None)

    def failed(exception_context: Any) -> None:
        span = getattr(exception_context.execution_context, _SPAN_ATTR, None)
        if span is not None:
            error = exception_context.original_exception
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            span.end()
            setattr(exception_context.execution_context, _SPAN_ATTR, None)

    hooks: list[tuple[str, Callable[..., None]]] = [
        ("before_cursor_execute", before),
        ("after_cursor_execute", after),
        ("handle_error", failed),
    ]
    for name, fn in hooks:
        event.listen(engine, name, fn)

    def remove() -> None:
        for name, fn in hooks:
            event.remove(engine, name, fn)

    return remove


# ---------------------------------------------------------------- logs


def add_trace_context(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """structlog processor: the active span's ids, in the hex form trace backends search by."""
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict


def _live_processors() -> list[Any]:
    """The processor list structlog is configured with: the very list object, not a copy.

    configure_logging sets `cache_logger_on_first_use=True`, so a logger that has logged once
    keeps a reference to this list. `structlog.configure(processors=new_list)` would leave every
    such logger (the module-level `log = structlog.get_logger()` ones, as soon as they log
    before tracing is set up) on the old list without trace ids. Editing the list in place
    reaches them too."""
    processors = structlog.get_config()["processors"]
    if not isinstance(processors, list):  # configured with a tuple: make it a list once
        processors = list(processors)
        structlog.configure(processors=processors)
    return processors


def _install_log_processor() -> None:
    processors = _live_processors()
    if add_trace_context in processors:
        return
    # Right after merge_contextvars when present, so the ids sit with request_id; else first.
    names = [getattr(p, "__name__", "") for p in processors]
    at = names.index("merge_contextvars") + 1 if "merge_contextvars" in names else 0
    processors.insert(at, add_trace_context)


def _remove_log_processor() -> None:
    processors = _live_processors()
    while add_trace_context in processors:
        processors.remove(add_trace_context)


# ---------------------------------------------------------------- jobs


class JobSpan:
    """Handle the worker uses to record a job's outcome on its span (or on nothing)."""

    def __init__(self, span: Span | None):
        self._span = span

    def outcome(self, outcome: str, *, status: str | None = None, error: BaseException | None = None) -> None:
        if self._span is None:
            return
        self._span.set_attribute("job.outcome", outcome)
        if status is not None:
            self._span.set_attribute("job.status", status)
        if error is not None:
            self._span.record_exception(error)
            self._span.set_status(Status(StatusCode.ERROR, type(error).__name__))


_NO_SPAN = JobSpan(None)


@contextmanager
def job_span(kind: str, *, job_id: int, attempts: int) -> Iterator[JobSpan]:
    """One span per job run. A shared do-nothing handle when tracing is off."""
    tracing = _current
    if tracing is None:
        yield _NO_SPAN
        return
    with tracing.tracer.start_as_current_span(
        f"job {kind}",
        kind=trace.SpanKind.CONSUMER,
        attributes={"job.kind": kind, "job.id": job_id, "job.attempts": attempts},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield JobSpan(span)
