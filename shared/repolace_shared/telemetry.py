"""Tracing: one task is one trace, from the enqueue request to the pull request.

**Off unless `TELEMETRY_OTLP_ENDPOINT` is set.** Then every call here is OpenTelemetry's own no-op, so
the tests, the CLI and the benchmark behave as if this module did not exist. The names are ours and not
the standard `OTEL_EXPORTER_OTLP_*` ones because the Docker CLI reads those and would start exporting
from inside a worker that runs it. They are read from the process environment only, never from `.env`,
so a benchmark child (whose environment is an allowlist) cannot turn it on by accident.

**Attributes are an allowlist** (`ATTRIBUTES`), enforced here and not left to the call sites, because
spans leave the host. Nothing a repository, an issue or a model wrote may go in one: no issue text, code,
diffs, tool arguments, test ids, paths or exception messages. A failure is recorded as its exception's
type. For a benchmark task this is also what keeps hidden test names out (`.claude/rules/no-oracle.md`).

**Telemetry never fails or delays a task.** Export runs on a background thread, a full queue drops spans,
and a bad attribute is dropped and logged.
"""

import os
import re
import threading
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
_provider: Any = None


def _checked(name: str, value: Any) -> str | bool | int | float | None:
    """The value to record, or None for one that may not be."""
    kind = ATTRIBUTES.get(name)
    if kind is float and isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return float(value)
    if kind is int and isinstance(value, int) and not isinstance(value, bool):
        return value
    if kind is bool and isinstance(value, bool):
        return value
    pattern = _MODEL_NAME if name == "llm.model" else _SAFE_TEXT
    if kind is str and isinstance(value, str) and len(value) <= _MAX_TEXT and pattern.fullmatch(value):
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


def install_provider(provider: Any) -> None:
    """Trace to `provider` from now on. `configure_telemetry` for a real one, tests for an in-memory one."""
    global _provider
    _provider = provider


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
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    token = os.environ.get(TOKEN_ENV, "").strip()
    exporter = OTLPSpanExporter(
        endpoint=f"{endpoint}/v1/traces",
        headers={"Authorization": f"Bearer {token}"} if token else None,
        timeout=EXPORT_TIMEOUT_SECONDS,
    )
    provider = TracerProvider(
        # Built directly: `Resource.create` also merges OTEL_RESOURCE_ATTRIBUTES and process details.
        resource=Resource({"service.name": f"repolace-{service}"}),
        shutdown_on_exit=False,
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    install_provider(provider)
    log.info("telemetry.started", service=service)
    return True


def shutdown() -> None:
    """Export what is queued and stop, giving up after `SHUTDOWN_TIMEOUT_SECONDS`.

    On a daemon thread with a bounded join, because the SDK's own flush can outlast the timeout it is given
    and an unreachable collector must not hold up a worker's exit.
    """
    provider = _provider
    if provider is None:
        return
    install_provider(None)
    worker = threading.Thread(target=provider.shutdown, name="telemetry-shutdown", daemon=True)
    worker.start()
    worker.join(SHUTDOWN_TIMEOUT_SECONDS)
