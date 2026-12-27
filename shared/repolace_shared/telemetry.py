"""Traces, logs and queue gauges: one task is one trace, from the enqueue request to the pull request.

**Off unless `TELEMETRY_OTLP_ENDPOINT` is set.** Then every call here is OpenTelemetry's own no-op, so
the tests, the CLI and the benchmark behave as if this module did not exist. The names are ours and not
the standard `OTEL_EXPORTER_OTLP_*` ones because the Docker CLI reads those and would start exporting
from inside a worker that runs it. They are read from the process environment only, never from `.env`,
so a benchmark child (whose environment is an allowlist) cannot turn it on by accident.

**Attributes are an allowlist** (`ATTRIBUTES`), enforced here and not left to the call sites, because
spans leave the host. Nothing a repository, an issue or a model wrote may go in one: no issue text, code,
diffs, tool arguments, test ids, paths or exception messages. A failure is recorded as its exception's
type. For a benchmark task this is also what keeps hidden test names out (`.claude/rules/no-oracle.md`).

A log line is exported as a reduced copy of the printed one (`logging._exportable`). Durations, failures, cost and tokens have no metric of
their own: the collector derives them from the spans.

**Telemetry never fails or delays a task.** Export runs on a background thread, a full queue drops spans,
and a bad attribute is dropped and logged.
"""

import math
import os
import re
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import structlog
from opentelemetry import trace
from opentelemetry.trace import SpanContext, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

log = structlog.get_logger()

ENDPOINT_ENV = "TELEMETRY_OTLP_ENDPOINT"
TOKEN_ENV = "TELEMETRY_OTLP_TOKEN"

#: Longest one export request, and longest `shutdown`, may take.
EXPORT_TIMEOUT_SECONDS = 5
SHUTDOWN_TIMEOUT_SECONDS = 5.0

#: Every attribute a span may carry, and its type. A `str` must also match `_SAFE_TEXT`: an identifier or
#: an enum value, which prose, code and paths are not. Only the model's name may hold a slash.
ATTRIBUTES: dict[str, type] = {
    "error.type": str,
    "task.id": str,
    "task.benchmark": bool,
    "task.queue_seconds": float,
    "task.status": str,
    "task.outcome": str,
    "task.stop_reason": str,
    "task.attempts": int,
    "task.cost_usd": float,
    "stage.name": str,
    "llm.stage": str,
    "llm.model": str,
    "llm.provider": str,
    "llm.attempt": int,
    "llm.input_tokens": int,
    "llm.cached_input_tokens": int,
    "llm.output_tokens": int,
    "llm.cost_usd": float,
    "llm.retries": int,
    "llm.error_kind": str,
    "tool.name": str,
    "tool.error": bool,
    "sandbox.kind": str,
    "sandbox.attempt": int,
    "sandbox.passed": int,
    "sandbox.failed": int,
    "sandbox.error": bool,
}
_SAFE_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]*")
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]*")
_MAX_TEXT = 120

_propagator = TraceContextTextMapPropagator()
#: The three SDK providers, or None while this process exports nothing of that kind.
_provider: Any = None
_logs: Any = None
_meters: Any = None

#: What `record_gauges` may send: the state of the queue, which no span shows.
GAUGES = frozenset({"tasks.queued", "tasks.running", "tasks.stale", "tasks.oldest_queued_seconds"})
_SEVERITIES = {"debug": 5, "info": 9, "warning": 13, "error": 17, "exception": 17, "critical": 21}


def is_identifier(name: str, value: str) -> bool:
    """Whether `value` is an id or an enum value, and not prose, code or a path."""
    pattern = _MODEL_NAME if name in ("llm.model", "model") else _SAFE_TEXT
    return len(value) <= _MAX_TEXT and pattern.fullmatch(value) is not None


def _checked(name: str, value: Any) -> str | bool | int | float | None:
    """The value to record, or None for one that may not be."""
    kind = ATTRIBUTES.get(name)
    if kind is float and isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return float(value)
    if kind is int and isinstance(value, int) and not isinstance(value, bool):
        return value
    if kind is bool and isinstance(value, bool):
        return value
    if kind is str and isinstance(value, str) and is_identifier(name, value):
        return value
    # The name only: the value is what was refused.
    log.error("telemetry.attribute.refused", attribute=name)
    return None


class Span:
    """What a call site gets: it can add allowlisted attributes and nothing else."""

    def __init__(self, span: trace.Span) -> None:
        self._span = span

    def set(self, attributes: Mapping[str, Any]) -> None:
        """Record these; a None value means "not known" and is left out."""
        if not self._span.is_recording():
            return
        for name, value in attributes.items():
            if value is not None and (checked := _checked(name, value)) is not None:
                self._span.set_attribute(name, checked)

    def failed(self, error_type: str) -> None:
        self.set({"error.type": error_type})
        self._span.set_status(Status(StatusCode.ERROR))

    @property
    def traceparent(self) -> str | None:
        """This span as a W3C `traceparent`, or None when tracing is off."""
        if not self._span.is_recording():
            return None
        carrier: dict[str, str] = {}
        _propagator.inject(carrier, trace.set_span_in_context(self._span))
        return carrier.get("traceparent")


@contextmanager
def span(name: str, attributes: Mapping[str, Any] | None = None, *, parent: str | None = None) -> Iterator[Span]:
    """A span around the block, a child of the current one, or of `parent` (a stored `traceparent`).

    An exception marks it failed by type and passes through unchanged. The SDK's own recording is off:
    it would attach the message and the traceback.
    """
    context = _propagator.extract({"traceparent": parent}) if parent else None
    tracer = trace.get_tracer("repolace", tracer_provider=_provider)
    with tracer.start_as_current_span(
        name, context=context, record_exception=False, set_status_on_exception=False
    ) as raw:
        wrapped = Span(raw)
        wrapped.set(attributes or {})
        try:
            yield wrapped
        except BaseException as exc:
            wrapped.failed(type(exc).__name__)
            raise


def current_ids() -> tuple[str, str] | None:
    """`(trace_id, span_id)` of the current span in hex, or None outside one."""
    context: SpanContext = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return trace.format_trace_id(context.trace_id), trace.format_span_id(context.span_id)


def install_provider(provider: Any, *, logs: Any = None, meters: Any = None) -> None:
    """Export to these from now on. `configure_telemetry` for real ones, tests for in-memory ones."""
    global _provider, _logs, _meters
    _provider, _logs, _meters = provider, logs, meters


def export_log(level: str, line: str) -> None:
    """Send one rendered log line, already reduced to what may leave the host, tied to the current span."""
    if _logs is None:
        return
    from opentelemetry.logs import SeverityNumber

    number = _SEVERITIES.get(level, 9)
    _logs.get_logger("repolace").emit(
        severity_number=SeverityNumber(number), severity_text=level, body=line, timestamp=time.time_ns()
    )


def gauges_enabled() -> bool:
    return _meters is not None


def record_gauges(values: Mapping[str, float]) -> None:
    """Send these values now. Blocks for up to one export timeout, so only a periodic job calls it.

    Sent at once and never repeated on a timer: when the job that measures them stops, the series stops
    too, instead of reporting its last value for ever.
    """
    if _meters is None:
        return
    meter = _meters.get_meter("repolace")
    for name, value in values.items():
        if name not in GAUGES:
            log.error("telemetry.gauge.refused", gauge=name)
            continue
        meter.create_gauge(name).set(value)
    _meters.force_flush(EXPORT_TIMEOUT_SECONDS * 1000)


def configure_telemetry(service: str) -> bool:
    """Start exporting from this process, if an endpoint is configured. Returns whether it did.

    Call it once per process, and in a Celery worker **in the child, after the fork**: the exporter owns a
    thread, and a thread does not survive a fork.
    """
    endpoint = os.environ.get(ENDPOINT_ENV, "").strip().rstrip("/")
    if not endpoint:
        return False
    if _provider is not None:
        return True
    # Imported here so a process with telemetry off does not load the SDK, protobuf and requests.
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    token = os.environ.get(TOKEN_ENV, "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else None

    def exporter(kind: Any, signal: str) -> Any:
        return kind(endpoint=f"{endpoint}/v1/{signal}", headers=headers, timeout=EXPORT_TIMEOUT_SECONDS)

    # Built directly: `Resource.create` also merges OTEL_RESOURCE_ATTRIBUTES and process details.
    resource = Resource({"service.name": f"repolace-{service}"})
    provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(exporter(OTLPSpanExporter, "traces")))
    logs = LoggerProvider(resource=resource, shutdown_on_exit=False)
    logs.add_log_record_processor(BatchLogRecordProcessor(exporter(OTLPLogExporter, "logs")))
    # No timer: `record_gauges` sends.
    reader = PeriodicExportingMetricReader(exporter(OTLPMetricExporter, "metrics"), export_interval_millis=math.inf)
    meters = MeterProvider([reader], resource=resource, shutdown_on_exit=False)
    install_provider(provider, logs=logs, meters=meters)
    log.info("telemetry.started", service=service)
    return True


def shutdown() -> None:
    """Export what is queued and stop, giving up after `SHUTDOWN_TIMEOUT_SECONDS`.

    On a daemon thread with a bounded join, because the SDK's own flush can outlast the timeout it is given
    and an unreachable collector must not hold up a worker's exit.
    """
    running = [p for p in (_provider, _logs, _meters) if p is not None]
    install_provider(None)
    # One thread each, so one that hangs does not cost the others their last batch.
    workers = [threading.Thread(target=p.shutdown, name="telemetry-shutdown", daemon=True) for p in running]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT_SECONDS
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()))
