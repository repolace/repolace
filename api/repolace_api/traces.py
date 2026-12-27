"""Read one task's finished trace from Tempo, for the task page's Timeline.

The API fetches it, never the browser. What Tempo returns is data from another service, so it is checked
again here: only the span names and attributes below are read, and a trace that is not this task's, or that
belongs to a benchmark task, is refused. Access to the task is the caller's job (`load_trace_id`).
"""

import asyncio
import base64
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import structlog
from fastapi.concurrency import run_in_threadpool
from repolace_shared.telemetry import is_identifier

log = structlog.get_logger()

#: The whole fetch, connection included. The fragment loads on its own, so the page never waits for it.
FETCH_TIMEOUT_SECONDS = 5.0
#: A task's few hundred spans are well under 1 MB.
MAX_TRACE_BYTES = 4_000_000
#: The most lines one group shows; the rest are counted.
MAX_STEPS = 200

#: Every attribute the page may use, and its type. Narrower than `telemetry.ATTRIBUTES`: what is not needed is not read.
SHOWN: dict[str, type] = {
    "error.type": str,
    "task.id": str,
    "task.benchmark": bool,
    "task.queue_seconds": float,
    "stage.name": str,
    "llm.model": str,
    "llm.attempt": int,
    "llm.input_tokens": int,
    "llm.output_tokens": int,
    "llm.cost_usd": float,
    "tool.name": str,
    "tool.error": bool,
    "sandbox.kind": str,
    "sandbox.attempt": int,
}
_TRACEPARENT = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")
#: What the steps are, by span name. A span with another name is not shown.
_STEP_KINDS = {"llm.call": "model", "tool.call": "tool", "sandbox.run": "sandbox", "sandbox.prepare": "prepare"}


class TraceUnavailable(Exception):
    """Tempo did not give a usable answer. Carries a fixed reason, never the response."""


def trace_id_of(traceparent: str | None) -> str | None:
    match = _TRACEPARENT.fullmatch(traceparent or "")
    return match.group(1) if match else None


@dataclass(frozen=True)
class RawSpan:
    id: str
    parent: str
    name: str
    start: int  # nanoseconds since the epoch
    end: int
    attrs: dict[str, Any]

    @property
    def seconds(self) -> float:
        return (self.end - self.start) / 1e9


@dataclass
class Step:
    """One model call, tool call or sandbox run."""

    kind: str  # model | tool | sandbox | prepare
    #: The model id, tool name or sandbox kind.
    name: str
    offset: float  # seconds after the task was enqueued
    seconds: float
    #: The exception's type, when one ended it.
    error: str | None = None
    #: A tool that answered the model with an error. Ordinary: the model reads it and goes on.
    tool_error: bool = False
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost: float | None = None
    #: Pauses before a retry of this model call.
    waits: int = 0
    waited: float = 0.0


@dataclass
class Group:
    """The steps of one attempt of one stage. `attempt` is None for a stage that has none."""

    stage: str
    attempt: int | None
    steps: list[Step]
    counts: Counter[str]
    hidden: int
    offset: float
    seconds: float
    cost: float | None


@dataclass
class Stage:
    name: str
    offset: float
    seconds: float
    error: str | None
    cost: float | None


@dataclass
class Timeline:
    queue_seconds: float | None
    total_seconds: float
    stages: list[Stage] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    #: False when the task's own span is missing: not exported yet, or the worker died.
    complete: bool = True


class TraceReader:
    def __init__(self, base_url: str, token: str = "", transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base_url = base_url
        self._headers = {"Accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        self._transport = transport

    async def timeline(self, trace_id: str, task_id: UUID) -> Timeline | None:
        """This task's timeline, or None when Tempo does not hold the trace. Raises only `TraceUnavailable`."""
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                body = await self._get(trace_id)
            # Up to 4 MB of JSON: off the event loop.
            return await run_in_threadpool(parse_timeline, body, task_id) if body is not None else None
        except TraceUnavailable as exc:
            log.warning("ui.timeline.unavailable", task_id=str(task_id), reason=str(exc))
            raise
        except (httpx.HTTPError, TimeoutError) as exc:
            # The type only: an httpx message can carry the URL.
            log.warning("ui.timeline.unavailable", task_id=str(task_id), reason=type(exc).__name__)
            raise TraceUnavailable(type(exc).__name__) from None

    async def _get(self, trace_id: str) -> bytes | None:
        # Redirects are not followed (httpx's default), so the token goes to this origin only, and
        # `trust_env` is off so a proxy variable cannot send it elsewhere.
        async with (
            httpx.AsyncClient(transport=self._transport, timeout=FETCH_TIMEOUT_SECONDS, trust_env=False) as client,
            client.stream("GET", f"{self._base_url}/api/v2/traces/{trace_id}", headers=self._headers) as response,
        ):
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise TraceUnavailable(f"status {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_TRACE_BYTES:
                    raise TraceUnavailable("too large")
            return bytes(body)


def _value(name: str, raw: dict[str, Any]) -> Any:
    """An allowlisted attribute's value in its declared type, or None."""
    kind = SHOWN[name]
    if kind is str:
        value = raw.get("stringValue")
        return value if isinstance(value, str) and is_identifier(name, value) else None
    if kind is bool:
        value = raw.get("boolValue")
        return value if isinstance(value, bool) else None
    number = raw.get("intValue", raw.get("doubleValue"))
    if number is None or isinstance(number, bool):
        return None
    parsed = int(number) if kind is int else float(number)
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _span_id(value: str) -> str:
    return base64.b64decode(value, validate=True).hex() if value else ""


def read_spans(body: bytes) -> list[RawSpan]:
    """The spans of a Tempo v2 answer (OTLP JSON). Raises `TraceUnavailable` for anything of another shape."""
    try:
        trace = json.loads(body).get("trace") or {}
        spans = []
        for resource in trace.get("resourceSpans", []):
            for scope in resource.get("scopeSpans", []):
                for raw in scope.get("spans", []):
                    start, end = int(raw["startTimeUnixNano"]), int(raw["endTimeUnixNano"])
                    if not (0 <= start < 2**63 and 0 <= end < 2**63):
                        raise ValueError
                    attrs = {
                        a["key"]: value
                        for a in raw.get("attributes", [])
                        if a["key"] in SHOWN and (value := _value(a["key"], a["value"])) is not None
                    }
                    spans.append(
                        RawSpan(
                            _span_id(raw["spanId"]), _span_id(raw.get("parentSpanId", "")), str(raw["name"]),
                            start, max(start, end), attrs,
                        )
                    )
        return spans
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise TraceUnavailable("unreadable answer") from None


def _total_cost(costs: list[float | None]) -> float | None:
    """None, not 0, when nothing was priced."""
    known = [c for c in costs if c is not None]
    return sum(known) if known else None


def _steps(stage: RawSpan, children: dict[str, list[RawSpan]], origin: int) -> list[tuple[int | None, Step]]:
    """The stage's model calls, tool calls and sandbox runs in time order, each with its attempt."""
    found: list[RawSpan] = []
    queue, seen = [stage], {stage.id}
    while queue:
        parent = queue.pop()
        for child in children.get(parent.id, []):
            if child.id in seen:
                continue
            seen.add(child.id)
            queue.append(child)
            # A sandbox run inside a tool call is that tool call: one line, not two.
            if child.name in _STEP_KINDS and not (child.name == "sandbox.run" and parent.name == "tool.call"):
                found.append(child)
    found.sort(key=lambda s: (s.start, -s.end))  # of two that start together, the one around the other first
    out: list[tuple[int | None, Step]] = []
    attempt: int | None = None
    for span in found:
        a = span.attrs
        # A tool call does not say which attempt it is in: it belongs to the model call before it.
        attempt = a.get("llm.attempt", a.get("sandbox.attempt", attempt))
        kind = _STEP_KINDS[span.name]
        waits = [c for c in children.get(span.id, []) if c.name == "llm.wait"]
        name = {"model": "llm.model", "tool": "tool.name", "sandbox": "sandbox.kind"}.get(kind)
        out.append(
            (
                attempt,
                Step(
                    kind=kind, name=a.get(name, "") if name else "",
                    offset=max(0.0, (span.start - origin) / 1e9), seconds=span.seconds,
                    error=a.get("error.type"), tool_error=a.get("tool.error", False),
                    tokens_in=a.get("llm.input_tokens"), tokens_out=a.get("llm.output_tokens"),
                    cost=a.get("llm.cost_usd"), waits=len(waits), waited=sum(w.seconds for w in waits),
                ),
            )
        )
    return out


def _group(stage: str, attempt: int | None, steps: list[Step]) -> Group:
    offset = min(s.offset for s in steps)
    return Group(
        stage=stage, attempt=attempt, steps=steps[:MAX_STEPS], counts=Counter(s.kind for s in steps),
        hidden=max(0, len(steps) - MAX_STEPS), offset=offset,
        seconds=max(s.offset + s.seconds for s in steps) - offset, cost=_total_cost([s.cost for s in steps]),
    )


def parse_timeline(body: bytes, task_id: UUID) -> Timeline | None:
    spans = read_spans(body)
    if not spans:
        return None
    # The id came from this task's row, so this only fails if the row or Tempo is wrong. Then show nothing.
    owners = {s.attrs["task.id"] for s in spans if "task.id" in s.attrs}
    if owners - {str(task_id)} or any(s.attrs.get("task.benchmark") for s in spans):
        raise TraceUnavailable("not this task's trace")

    children: dict[str, list[RawSpan]] = {}
    for span in spans:
        children.setdefault(span.parent, []).append(span)
    run = next((s for s in spans if s.name == "task.run"), None)
    queued = run.attrs.get("task.queue_seconds") if run else None
    origin = run.start - int((queued or 0.0) * 1e9) if run else min(s.start for s in spans)
    end = run.end if run else max(s.end for s in spans)

    timeline = Timeline(queue_seconds=queued, total_seconds=max(0.0, (end - origin) / 1e9), complete=run is not None)
    for span in sorted((s for s in spans if s.name.startswith("stage.") and "stage.name" in s.attrs), key=lambda s: s.start):
        steps = _steps(span, children, origin)
        name = span.attrs["stage.name"]
        timeline.stages.append(
            Stage(
                name=name, offset=max(0.0, (span.start - origin) / 1e9), seconds=span.seconds,
                error=span.attrs.get("error.type"), cost=_total_cost([s.cost for _, s in steps]),
            )
        )
        by_attempt: dict[int | None, list[Step]] = {}
        for attempt, step in steps:
            by_attempt.setdefault(attempt, []).append(step)
        timeline.groups += [_group(name, attempt, group) for attempt, group in by_attempt.items()]
    return timeline
