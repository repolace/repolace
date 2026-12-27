"""The task page's Timeline: read from Tempo by the API, for a finished product task only.

Tempo is an `httpx.MockTransport`. Access is held in `test_api_access_db.py`.
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from api_support import seed_repo, seed_task
from repolace_api.config import UiSettings
from repolace_api.traces import MAX_STEPS, MAX_TRACE_BYTES, SHOWN, TraceReader, parse_timeline
from repolace_api.ui.pipeline import STAGE_DOING
from repolace_api.ui.timeline import build_timeline
from repolace_shared.db.models import TaskStatus
from repolace_shared.telemetry import ATTRIBUTES
from ui_support import ui_app

TRACE = "ab" * 16
PARENT = f"00-{TRACE}-{'cd' * 8}-01"
T0 = 1_798_366_340_000_000_000
SENTINEL = "SENTINEL text from an issue"


def attr(key, value):
    kind = {bool: "boolValue", int: "intValue", float: "doubleValue", str: "stringValue"}[type(value)]
    return {"key": key, "value": {kind: str(value) if type(value) is int else value}}


def span(number: int, parent: int | None, name: str, start: float, end: float, **attrs):
    def ident(n):
        return base64.b64encode(n.to_bytes(8, "big")).decode()

    return {
        "spanId": ident(number), **({"parentSpanId": ident(parent)} if parent else {}), "name": name,
        "startTimeUnixNano": str(T0 + int(start * 1e9)), "endTimeUnixNano": str(T0 + int(end * 1e9)),
        "attributes": [attr(k.replace("__", "."), v) for k, v in attrs.items()], "status": {},
    }


def body(*spans) -> bytes:
    return json.dumps({"trace": {"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]}}).encode()


def a_run(task_id, *, benchmark=False) -> list[dict]:
    """Queued 10 s, cloned 5 s, then an agent stage with two attempts."""
    call = {"llm__model": "vertex_ai/gemini-3.1-pro-preview", "llm__input_tokens": 1200, "llm__output_tokens": 80, "llm__cost_usd": 0.01}
    return [
        span(1, None, "task.enqueue", 0, 0.1, task__id=str(task_id)),
        span(2, 1, "task.run", 10, 110, task__id=str(task_id), task__benchmark=benchmark, task__queue_seconds=10.0),
        span(3, 2, "stage.clone", 10, 15, stage__name="clone"),
        span(4, 2, "stage.agent", 15, 100, stage__name="agent"),
        span(5, 4, "llm.call", 15, 35, llm__attempt=1, **call),
        span(6, 5, "llm.wait", 16, 28, llm__error_kind="quota"),
        span(7, 4, "tool.call", 35, 36, tool__name="read_file", tool__error=True),
        span(8, 4, "tool.call", 36, 46, tool__name="run_tests", tool__error=False),
        span(9, 8, "sandbox.run", 36, 46, sandbox__kind="probe"),
        span(10, 4, "sandbox.run", 46, 60, sandbox__kind="scored", sandbox__attempt=1),
        span(11, 4, "llm.call", 60, 90, llm__attempt=2, **call),
        span(12, 2, "stage.push", 100, 105, stage__name="push", error__type="GitError"),
    ]


def drop(spans, *names):
    return [s for s in spans if s["name"] not in names]


# --------------------------------------------------------------------------- reading a trace


def test_the_page_reads_only_attributes_that_spans_carry():
    assert {k: ATTRIBUTES.get(k) for k in SHOWN} == SHOWN


def test_a_trace_becomes_stages_and_one_group_per_attempt():
    task_id = uuid4()
    timeline = parse_timeline(body(*a_run(task_id)), task_id)

    assert timeline.complete and timeline.queue_seconds == 10 and timeline.total_seconds == pytest.approx(110)
    assert [(s.name, s.offset, s.seconds, s.error) for s in timeline.stages] == [
        ("clone", 10, 5, None), ("agent", 15, 85, None), ("push", 100, 5, "GitError"),
    ]
    assert timeline.stages[1].cost == pytest.approx(0.02) and timeline.stages[0].cost is None
    first, second = timeline.groups
    assert (first.attempt, second.attempt) == (1, 2)
    # The wait is part of its call, and the sandbox run inside `run_tests` is that tool call.
    assert [(s.kind, s.name) for s in first.steps] == [
        ("model", "vertex_ai/gemini-3.1-pro-preview"), ("tool", "read_file"), ("tool", "run_tests"), ("sandbox", "scored"),
    ]
    assert (first.steps[0].waits, first.steps[0].waited) == (1, 12)
    assert first.steps[1].tool_error and not first.steps[2].tool_error


def test_every_bar_stays_inside_its_window():
    task_id = uuid4()
    view = build_timeline(parse_timeline(body(*a_run(task_id)), task_id))
    for line in [*view.lines, *(line for g in view.groups for line in g.lines)]:
        assert line.x >= 0 and line.width > 0 and line.x + line.width <= 100.01, line


def test_a_failed_step_is_marked_and_a_tool_error_is_not_a_failure():
    task_id = uuid4()
    view = build_timeline(parse_timeline(body(*a_run(task_id)), task_id))
    assert [(line.label, line.problem) for line in view.lines if line.failed] == [(STAGE_DOING["push"], "failed: GitError")]
    refused = view.groups[0].lines[1]
    assert refused.problem == "returned an error" and not refused.failed


def test_a_build_inside_the_baseline_run_is_in_the_same_group():
    task_id = uuid4()
    spans = [
        span(1, None, "task.run", 0, 20), span(2, 1, "stage.verify_baseline", 0, 20, stage__name="verify_baseline"),
        span(4, 3, "sandbox.prepare", 0, 15), span(3, 2, "sandbox.run", 0, 20, sandbox__kind="scored", sandbox__attempt=0),
    ]
    (group,) = parse_timeline(body(*spans), task_id).groups
    assert [s.kind for s in group.steps] == ["sandbox", "prepare"]


def test_an_instant_task_draws():
    task_id = uuid4()
    spans = [span(1, None, "task.run", 0, 0, task__id=str(task_id)), span(2, 1, "stage.clone", 0, 0, stage__name="clone")]
    assert build_timeline(parse_timeline(body(*spans), task_id)).lines[0].width == 100


def test_a_long_group_is_cut_and_says_so():
    task_id = uuid4()
    tools = [span(100 + i, 2, "tool.call", i, i + 1, tool__name="grep") for i in range(MAX_STEPS + 7)]
    timeline = parse_timeline(body(span(1, None, "task.run", 0, 999), span(2, 1, "stage.agent", 0, 999, stage__name="agent"), *tools), task_id)
    (group,) = timeline.groups
    assert len(group.steps) == MAX_STEPS and group.hidden == 7 and group.counts["tool"] == MAX_STEPS + 7


# --------------------------------------------------------------------------- the section


class Tempo:
    """Answers every request with `answer` and keeps the requests."""

    def __init__(self, answer):
        self.answer, self.requests = answer, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, httpx.Response) else httpx.Response(200, content=self.answer)


async def get(session_factory, path: str, tempo: Tempo | None, token: str = "") -> httpx.Response:
    app = ui_app(session_factory)
    app.state.trace_reader = tempo and TraceReader("http://tempo.test:3200", token, transport=httpx.MockTransport(tempo))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


async def finished(session, **overrides):
    fields = {
        "status": TaskStatus.COMPLETED, "traceparent": PARENT, "completed_at": datetime.now(UTC) - timedelta(hours=1),
    }
    return await seed_task(session, await seed_repo(session), **{**fields, **overrides})


ASKS_AGAIN = 'hx-trigger="load delay:5s"'


@pytest.mark.anyio
@pytest.mark.db
class TestTheSection:
    async def test_it_shows_stages_calls_tools_and_costs(self, db_session, db_session_factory):
        task = await finished(db_session)
        tempo = Tempo(body(*a_run(task.id)))
        page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", tempo, token="read-only")

        assert page.status_code == 200
        for text in (
            "Waiting in the queue", STAGE_DOING["clone"], "attempt 1", "attempt 2", "Gemini 3.1 Pro Preview", "read_file",
            "returned an error", "1,200 tokens in, 80 out", "waited 12 s to retry", "Test run", "$0.0200", "failed: GitError",
        ):
            assert text in page.text, text
        assert ASKS_AGAIN not in page.text and "style=" not in page.text
        (request,) = tempo.requests
        assert request.url == f"http://tempo.test:3200/api/v2/traces/{TRACE}"
        assert request.headers["Authorization"] == "Bearer read-only"
        assert "read-only" not in page.text and TRACE not in page.text

    async def test_the_page_and_its_last_poll_load_the_section_without_asking_tempo(self, db_session, db_session_factory):
        task = await finished(db_session)
        tempo = Tempo(httpx.ConnectError("down"))
        for path in (f"/ui/tasks/{task.id}", f"/ui/tasks/{task.id}/live"):
            page = await get(db_session_factory, path, tempo)
            assert page.status_code in (200, 286) and f'hx-get="/ui/tasks/{task.id}/timeline"' in page.text
        assert tempo.requests == []

    @pytest.mark.parametrize(
        ("overrides", "configured"),
        [
            ({"status": TaskStatus.RUNNING}, True),
            ({"status": TaskStatus.QUEUED}, True),
            ({"eval_run_id": "r1", "instance_id": "i-1", "run_index": 0}, True),
            ({}, False),
        ],
        ids=["running", "queued", "benchmark", "not configured"],
    )
    async def test_there_is_none(self, db_session, db_session_factory, overrides, configured):
        task = await finished(db_session, **overrides)
        tempo = Tempo(body(*a_run(task.id)))
        reader = tempo if configured else None
        assert (await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", reader)).status_code == 404
        page = await get(db_session_factory, f"/ui/tasks/{task.id}", reader)
        assert page.status_code == 200 and "Timeline" not in page.text
        assert tempo.requests == []

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.ConnectError(SENTINEL),
            httpx.ReadTimeout(SENTINEL),
            httpx.Response(500, text=SENTINEL),
            httpx.Response(401, text=SENTINEL),
            httpx.Response(302, headers={"Location": "http://elsewhere.test/"}),
            SENTINEL.encode(),
            b"[]",
            b'{"trace": {"resourceSpans": 7}}',
            body({**span(1, None, "task.run", 0, 1), "endTimeUnixNano": "9" * 400}),
            b"x" * (MAX_TRACE_BYTES + 1),
        ],
        ids=["down", "slow", "500", "401", "redirect", "not json", "a list", "wrong shape", "huge number", "too large"],
    )
    async def test_a_broken_tempo_is_one_sentence(self, db_session, db_session_factory, answer):
        task = await finished(db_session)
        tempo = Tempo(answer)
        page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", tempo)
        assert page.status_code == 200 and "could not be loaded" in page.text
        assert "SENTINEL" not in page.text and len(tempo.requests) == 1

    @pytest.mark.parametrize("answer", [httpx.Response(404), b'{"trace":{},"metrics":{}}'], ids=["404", "empty"])
    async def test_an_expired_trace_is_said_to_be_gone(self, db_session, db_session_factory, answer):
        task = await finished(db_session)
        page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", Tempo(answer))
        assert "There is no trace for this task" in page.text and ASKS_AGAIN not in page.text

    @pytest.mark.parametrize("traceparent", [None, "../../secrets", f"00-{TRACE}/../x-{'cd' * 8}-01"])
    async def test_a_task_without_a_usable_trace_id_asks_nothing(self, db_session, db_session_factory, traceparent):
        task = await finished(db_session, traceparent=traceparent)
        tempo = Tempo(body())
        page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", tempo)
        assert "There is no trace for this task" in page.text and tempo.requests == []

    async def test_a_trace_still_arriving_is_asked_for_again_and_then_not(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        fields = {"status": TaskStatus.FAILED, "traceparent": PARENT}
        fresh = await seed_task(db_session, repo, completed_at=datetime.now(UTC), **fields)
        old = await seed_task(db_session, repo, completed_at=datetime.now(UTC) - timedelta(minutes=3), **fields)

        async def page(task, spans):
            return (await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", Tempo(body(*spans)))).text

        assert ASKS_AGAIN in await page(fresh, [])
        assert ASKS_AGAIN in await page(fresh, drop(a_run(fresh.id), "task.run"))
        assert ASKS_AGAIN not in await page(fresh, a_run(fresh.id))
        # A worker that died never sends its last spans: show what arrived, and say so.
        partial = await page(old, drop(a_run(old.id), "task.run"))
        assert ASKS_AGAIN not in partial and "parts of this timeline are missing" in partial
        assert STAGE_DOING["clone"] in partial

    async def test_another_tasks_trace_or_a_benchmark_trace_is_refused(self, db_session, db_session_factory):
        task = await finished(db_session)
        for spans in (a_run(uuid4()), a_run(task.id, benchmark=True)):
            page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", Tempo(body(*spans)))
            assert "could not be loaded" in page.text and "read_file" not in page.text

    async def test_text_in_a_span_never_reaches_the_page(self, db_session, db_session_factory):
        """Whoever can write to Tempo still cannot put prose or markup on the page."""
        task = await finished(db_session)
        planted = f"<img src=x> {SENTINEL}"
        spans = [
            *a_run(task.id),
            span(20, 4, "llm.call", 61, 62, llm__attempt=1, llm__model=planted),
            span(21, 4, "tool.call", 62, 63, tool__name=planted, error__type=planted),
            span(22, 4, "sandbox.run", 63, 64, sandbox__kind=planted, prompt=planted),
            span(23, 4, planted, 64, 65),
            span(24, 2, "stage.x", 65, 66, stage__name=planted),
        ]
        page = await get(db_session_factory, f"/ui/tasks/{task.id}/timeline", Tempo(body(*spans)))
        assert "Tool call" in page.text and "SENTINEL" not in page.text and "<img" not in page.text


def test_the_setting_is_an_origin_or_empty():
    assert UiSettings(_env_file=None, tempo_url=" http://tempo:3200/ ").tempo_url == "http://tempo:3200"
    assert UiSettings(_env_file=None, tempo_url="").tempo_url == ""
    for bad in ("tempo:3200", "http://tempo:3200/path", "file:///etc", "http://user@tempo"):
        with pytest.raises(ValueError):
            UiSettings(_env_file=None, tempo_url=bad)
