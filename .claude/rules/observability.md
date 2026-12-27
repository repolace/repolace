---
paths:
  - "shared/repolace_shared/telemetry.py"
  - "shared/repolace_shared/logging.py"
  - "pipeline/**"
  - "gateway/**"
  - "verify/**"
  - "worker/**"
---

## Tracing (decided)

One task is one trace, from the enqueue request to the pull request. `shared/repolace_shared/telemetry.py` is the only module that imports OpenTelemetry outside tests; every call site uses its `span()`.

- **Off unless `TELEMETRY_OTLP_ENDPOINT` is set** in the process environment (never read from `.env`). Our own names, not `OTEL_EXPORTER_OTLP_*`, because the Docker CLI reads those and the worker runs it.
- **The trace context is `tasks.traceparent` (migration 0022), not a Celery header.** The sweeper republishes a lost message with no memory of the first, so a header would start a second trace; the row also gives the task page its trace id. A row enqueued with tracing off gets the trace of its run.
- **Attributes are an allowlist, enforced in `telemetry.py`**, because spans leave the host. Nothing an issue, a repository or a model wrote: no text, code, diffs, tool arguments, test ids, paths or exception messages. A tool name is the model's text until it matches a tool, so an unmatched one is recorded as `unknown`. A failure is its exception's type; the SDK's own exception recording is off, because it attaches the message and traceback. Sandbox spans carry counts, for the reason in `no-oracle.md`. A sentinel test runs a whole task and searches every span (`pipeline/tests/test_pipeline_trace_db.py`).
- **Never in a task's way.** Export is on a background thread, a full queue drops spans, `shutdown()` gives up after 5 s. There is no flush at the end of a task: the SDK's flush ignores its timeout, so an unreachable collector would hold up the next task. Spans go out within the batch interval, or when the child exits.
- **The exporter starts in the Celery child, after the fork** (`_init_child`); its thread does not survive one. A child that is killed loses what it had not sent, and its open spans: a span is exported when it ends. So the live pipeline view reads `task_stages`, not spans.

| Span | Where |
|---|---|
| `task.enqueue` (root) | `api/repolace_api/routes/repos.py::enqueue_task`, after every refusal |
| `task.run` | `pipeline/repolace_pipeline/run.py::run_task`, after the claim |
| `stage.<name>` | `run.py::_stage` |
| `llm.call` | `gateway/repolace_gateway/client.py::LLMClient.complete`, retries and fallback inside it |
| `tool.call` | `agents/repolace_agents/tools/base.py::ToolBox.dispatch` |
| `sandbox.run`, `sandbox.prepare` | `verify/verify/stage.py` |
