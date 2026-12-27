"""One task is one connected trace, and nothing a repository, an issue or a model wrote is in it.

`run_task` with the real graph, tools, gateway client and verifier, against an in-memory exporter.
"""

import dataclasses
import json

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pipeline_llm_support import GREEN_AFTER, RED_BASELINE, ScriptedProvider, call, happy_script, reply, run_real
from pipeline_support import reload, seed_task
from repolace_shared import telemetry
from repolace_shared.db.models import TaskStatus
from repolace_shared.logging import configure_logging
from verify.testing import FakeBackend

pytestmark = [pytest.mark.anyio, pytest.mark.db, pytest.mark.usefixtures("embedder")]

SENTINEL = "ZQSENTINELZQ"


@pytest.fixture
def exporter():
    memory = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(memory))
    telemetry.install_provider(provider)
    yield memory
    telemetry.install_provider(None)


def by_name(exporter):
    found = {}
    for span in exporter.get_finished_spans():
        found.setdefault(span.name, []).append(span)
    return found


async def test_a_task_is_one_trace_under_the_enqueue_span(db_session, db_session_factory, origin_url, exporter):
    with telemetry.span("task.enqueue") as enqueue:
        stored = enqueue.traceparent
    task = await seed_task(db_session, traceparent=stored)
    backend = FakeBackend(results=[RED_BASELINE, GREEN_AFTER, GREEN_AFTER])

    await run_real(db_session_factory, origin_url, task, ScriptedProvider(happy_script()), backend)

    spans = exporter.get_finished_spans()
    assert len({s.context.trace_id for s in spans}) == 1
    ids = {s.context.span_id: s for s in spans}
    roots = [s for s in spans if s.parent is None]
    assert [s.name for s in roots] == ["task.enqueue"]
    assert all(s.parent.span_id in ids for s in spans if s.parent), "no span hangs from a missing parent"

    named = by_name(exporter)
    (run,) = named["task.run"]
    assert run.attributes["task.status"] == "pr_opened" and run.attributes["task.outcome"] == "passed"
    assert run.attributes["task.cost_usd"] == pytest.approx(0.003)
    assert run.attributes["task.queue_seconds"] >= 0
    stages = [s for s in spans if s.name.startswith("stage.")]
    assert {"stage.clone", "stage.verify_baseline", "stage.agent", "stage.push", "stage.pr", "stage.finalize"} <= {s.name for s in stages}
    (agent,) = named["stage.agent"]
    assert len(named["llm.call"]) == 5

    def ancestors(span):
        while span.parent:
            span = ids[span.parent.span_id]
            yield span.name

    assert all("stage.agent" in ancestors(s) for s in named["llm.call"] + named["tool.call"])
    assert sorted(s.attributes["sandbox.kind"] for s in named["sandbox.run"]) == ["probe", "scored", "scored"]
    assert agent.status.status_code is not StatusCode.ERROR


async def test_a_row_enqueued_without_tracing_gets_the_trace_of_its_run(
    db_session, db_session_factory, origin_url, exporter
):
    task = await seed_task(db_session)
    backend = FakeBackend(results=[RED_BASELINE, GREEN_AFTER, GREEN_AFTER])

    await run_real(db_session_factory, origin_url, task, ScriptedProvider(happy_script()), backend)

    row, _ = await reload(db_session_factory, task.id)
    (run,) = by_name(exporter)["task.run"]
    assert row.traceparent.split("-")[1] == format(run.context.trace_id, "032x")


async def test_with_tracing_off_the_row_stays_null(db_session, db_session_factory, origin_url):
    task = await seed_task(db_session)
    backend = FakeBackend(results=[RED_BASELINE, GREEN_AFTER, GREEN_AFTER])

    await run_real(db_session_factory, origin_url, task, ScriptedProvider(happy_script()), backend)

    row, _ = await reload(db_session_factory, task.id)
    assert row.status is TaskStatus.PR_OPENED and row.traceparent is None


async def run_with_sentinels(db_session, factory, origin_url):
    """A task that opens its PR, with the sentinel in the issue, the model's replies, a test id and the output."""
    task = await seed_task(db_session, issue_title=f"{SENTINEL} title", issue_body=f"{SENTINEL} body")
    script = [
        reply(call(SENTINEL, path=SENTINEL), content=SENTINEL),  # a tool that does not exist
        reply(call("read_file", path=f"{SENTINEL}.py")),
        *happy_script()[:-1],
        reply(call("submit", summary=f"{SENTINEL} summary")),
    ]
    # Red before and after, so it is neither fixed nor silenced and the run ends normally.
    baseline, after = (
        dataclasses.replace(r, stdout_tail=SENTINEL, failed=(*r.failed, f"tests/test_x.py::{SENTINEL}"))
        for r in (RED_BASELINE, GREEN_AFTER)
    )
    provider = ScriptedProvider(script)
    result, _ = await run_real(factory, origin_url, task, provider, FakeBackend(results=[baseline, after, after]))
    assert result.status is TaskStatus.PR_OPENED and provider.unused == 0, "the whole pipeline ran"
    assert SENTINEL in provider.request_text(0), "the control: the text did reach the model"
    return task


async def test_no_text_from_the_issue_the_model_or_the_tests_is_in_any_span(
    db_session, db_session_factory, origin_url, exporter
):
    await run_with_sentinels(db_session, db_session_factory, origin_url)

    spans = exporter.get_finished_spans()
    assert "unknown" in {s.attributes.get("tool.name") for s in spans}
    assert SENTINEL not in "".join(s.to_json() for s in spans)


async def test_no_text_from_the_issue_the_model_or_the_tests_is_in_an_exported_log_line(
    db_session, db_session_factory, origin_url, monkeypatch
):
    lines = []
    monkeypatch.setattr(telemetry, "export_log", lambda level, line: lines.append(line))
    before = structlog.get_config()
    configure_logging("test")
    try:
        task = await run_with_sentinels(db_session, db_session_factory, origin_url)
    finally:
        structlog.configure(**before)
        structlog.contextvars.clear_contextvars()

    events = [json.loads(line) for line in lines]
    assert {"pipeline.task.claimed", "pipeline.score", "gateway.call"} <= {e["event"] for e in events}
    assert all(e["task_id"] == str(task.id) for e in events if e["event"].startswith("pipeline."))
    assert SENTINEL not in "".join(lines)


async def test_a_failed_stage_and_its_task_read_as_failed(db_session, db_session_factory, exporter, tmp_path):
    task = await seed_task(db_session)

    result, _ = await run_real(
        db_session_factory, f"file://{tmp_path}/{SENTINEL}", task, ScriptedProvider([]), FakeBackend(results=[])
    )

    assert result.status is TaskStatus.FAILED
    named = by_name(exporter)
    for name in ("stage.clone", "task.run"):
        (span,) = named[name]
        assert span.status.status_code is StatusCode.ERROR and span.status.description is None
    assert SENTINEL not in "".join(s.to_json() for s in exporter.get_finished_spans())
