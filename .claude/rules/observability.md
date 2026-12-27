---
paths:
  - "shared/repolace_shared/telemetry.py"
  - "shared/repolace_shared/logging.py"
  - "pipeline/**"
  - "gateway/**"
  - "verify/**"
  - "worker/**"
  - "infra/observability/**"
---

## The Grafana stack (decided)

`infra/observability/` is one set of files for the laptop and the server. The collector takes OTLP with a bearer token and is the only way in.

- **Span metrics are stored as deltas** (Prometheus's experimental `otlp-native-delta-ingestion`), read with `sum_over_time`. Measured with running totals first: `increase()` missed the first value of every series, so a handful of tasks showed as 0 tasks and no spend, and every collector restart would repeat it. With deltas, seven synthetic tasks sent across a restart added up exactly. Recheck this on a Prometheus upgrade.
- **`task.id` is never a metric label**, only a span attribute; a test holds it.
- **`shared/tests/test_observability_config.py` holds the panels and alerts to the code**: every attribute the collector reads is in `telemetry.ATTRIBUTES`, and every metric and label a panel names exists. Rename a span attribute and it fails there, not as an empty panel.
- **A silent maintenance worker is an alert**, because the queue gauges are sent only when measured.

- **On AWS it has its own VM in the app host's VPC** (`infra/aws/stacks/obs_stack.py`, running since 2026-12-27). Two ports, open to the app host's security group only, each with its own token: Tempo has no login, so `Caddyfile` passes one request shape, a GET of one trace id. Grafana is reached by SSM port forwarding, never a hostname. `deploy-obs.sh` ends by sending a trace, reading it back and checking that wrong tokens are refused.

## Metrics and logs (decided)

- **The app sends one kind of metric: the queue** (`tasks.queued`, `tasks.running`, `tasks.stale`, `tasks.oldest_queued_seconds`), measured from the rows every 60 s by the maintenance worker's `repolace.queue_stats`. Durations, failures, cost and tokens are derived from spans by the collector, so they cannot disagree with the traces. The gauges are sent once per measurement and never repeated on a timer, so a dead maintenance worker is a missing series, which can raise an alert, and not a stale number.
- **A log line has two forms.** The printed one keeps everything, credentials redacted field by field. The exported one keeps numbers and identifiers, a list's length and an error's type; other text is `<withheld>` (`logging._exportable`). Product log lines name test ids and carry error messages on purpose, for someone on the host; Loki is a second place and does not need them. To see the text, use the task id on the host.
- **Logs are exported from the process, never read from Docker's log files**, which also hold sandbox output and so hidden test names. Lines from the standard `logging` module (uvicorn, Celery) are printed only.
- `trace_id` and `span_id` are on every line written inside a span.

## Tracing (decided)

One task is one trace, from the enqueue request to the pull request. `shared/repolace_shared/telemetry.py` is the only module that imports OpenTelemetry outside tests; every call site uses its `span()`.

- **Off unless `TELEMETRY_OTLP_ENDPOINT` is set** in the process environment (never read from `.env`). Our own names, not `OTEL_EXPORTER_OTLP_*`, because the Docker CLI reads those and the worker runs it.
- **The trace context is `tasks.traceparent` (migration 0022), not a Celery header.** The sweeper republishes a lost message with no memory of the first, so a header would start a second trace; the row also gives the task page its trace id. A row enqueued with tracing off gets the trace of its run.
- **Attributes are an allowlist, enforced in `telemetry.py`**, because spans leave the host. Nothing an issue, a repository or a model wrote: no text, code, diffs, tool arguments, test ids, paths or exception messages. A tool name is the model's text until it matches a tool, so an unmatched one is recorded as `unknown`. A failure is its exception's type; the SDK's own exception recording is off, because it attaches the message and traceback. Sandbox spans carry counts, for the reason in `no-oracle.md`. A sentinel test runs a whole task and searches every span (`pipeline/tests/test_pipeline_trace_db.py`).
- **Never in a task's way.** Export is on a background thread, a full queue drops spans, `shutdown()` gives up after 5 s. There is no flush at the end of a task: the SDK's flush ignores its timeout, so an unreachable collector would hold up the next task. Spans go out within the batch interval, or when the child exits.
- **The exporter starts in the Celery child, after the fork** (`_init_child`); its thread does not survive one. A child that is killed loses what it had not sent, and its open spans: a span is exported when it ends. So the live pipeline view reads `task_stages`, not spans, and the task page's Timeline (`api-and-ui.md`) appears only when the task has finished.

| Span | Where |
|---|---|
| `task.enqueue` (root) | `api/repolace_api/routes/repos.py::enqueue_task`, after every refusal |
| `task.run` | `pipeline/repolace_pipeline/run.py::run_task`, after the claim |
| `stage.<name>` | `run.py::_stage` |
| `llm.call` | `gateway/repolace_gateway/client.py::LLMClient.complete`, retries and fallback inside it |
| `llm.wait` | the pause before each retry; `llm.error_kind` is `quota` for a 429 |
| `tool.call` | `agents/repolace_agents/tools/base.py::ToolBox.dispatch` |
| `sandbox.run`, `sandbox.prepare` | `verify/verify/stage.py` |
