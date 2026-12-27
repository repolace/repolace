"""A task from the enqueue request to its pull request, through a real broker and a real worker process.

What is real and what is not is in `e2e_worker.py`.
"""

import asyncio
import json
import os
import signal
import subprocess
import time
import uuid

import httpx
import pytest
from api_support import FakeGithub, raw_issue, seed_repo
from repolace_api.deps import ALL_ACCESS, get_github_client, require_viewer
from repolace_api.main import app
from repolace_api.publisher import CeleryTaskPublisher
from repolace_api.spend_cap import daily_spend_cap
from repolace_shared import telemetry
from repolace_shared.db.models import Task, TaskOutcome, TaskStatus

pytestmark = [pytest.mark.anyio, pytest.mark.e2e, pytest.mark.db]

SENTINEL = "ZQSENTINELZQ"
#: The maintenance worker's intervals, shortened from minutes to about a second.
FAST = {
    "WORKER_SWEEPER_MIN_AGE_SECONDS": "1",
    "WORKER_SWEEPER_INTERVAL_SECONDS": "1",
    "WORKER_REAPER_INTERVAL_SECONDS": "1",
    "WORKER_QUEUE_STATS_INTERVAL_SECONDS": "1",
}
DEAD_BROKER = "amqp://nobody:nobody@127.0.0.1:1//"


@pytest.fixture
async def enqueue(db_session, db_session_factory, collector, monkeypatch):
    """POST the task to the real app, as the browser does. Returns the task id."""
    repo = await seed_repo(db_session)
    issue = raw_issue(7, title=f"parse_config crashes on an empty file {SENTINEL}", body=f"{SENTINEL} body")
    monkeypatch.setenv("TELEMETRY_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("TELEMETRY_OTLP_TOKEN", "e2e-token")
    monkeypatch.setattr(app.state, "session_factory", db_session_factory, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_github_client, lambda: FakeGithub(issue))
    monkeypatch.setitem(app.dependency_overrides, require_viewer, lambda: ALL_ACCESS)
    monkeypatch.setitem(app.dependency_overrides, daily_spend_cap, lambda: None)
    telemetry.configure_telemetry("api")

    async def post(broker: str) -> uuid.UUID:
        # Celery reads this variable itself and prefers it to the address it is given.
        monkeypatch.setenv("CELERY_BROKER_URL", broker)
        publisher = CeleryTaskPublisher(broker)
        monkeypatch.setattr(app.state, "publisher", publisher, raising=False)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                response = await client.post(f"/repos/{repo.id}/tasks", json={"issue_number": 7})
        finally:
            publisher.close()
        assert response.status_code == 201, response.text
        return uuid.UUID(response.json()["id"])

    yield post
    await asyncio.to_thread(telemetry.shutdown)


@pytest.fixture
def settled(db_session_factory):
    """Wait until the task's row is as asked, and return it."""

    async def wait(task_id, *statuses, seconds=60, workers=()) -> Task:
        deadline = time.monotonic() + seconds
        while True:
            async with db_session_factory() as session:
                row = await session.get(Task, task_id)
            if row.status in statuses:
                return row
            logs = "\n".join(w.log()[-4000:] for w in workers)
            assert time.monotonic() < deadline, f"still {row.status} ({row.error_message})\n{logs}"
            await asyncio.sleep(0.1)

    return wait


DONE = (TaskStatus.PR_OPENED, TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CONFLICTING)


def pull_requests(state):
    path = state / "pull_requests.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def trace_of(collector, row):
    """The task's spans by name, after checking they are one tree that hangs from the enqueue request."""
    trace_id = row.traceparent.split("-")[1]
    spans = [(service, s) for service, s in collector.spans() if s.trace_id.hex() == trace_id]
    ids = {s.span_id for _, s in spans}
    assert [(service, s.name) for service, s in spans if not s.parent_span_id] == [("repolace-api", "task.enqueue")]
    assert all(s.parent_span_id in ids for _, s in spans if s.parent_span_id), "a span hangs from a missing parent"
    named = {}
    for service, span in spans:
        named.setdefault(span.name, []).append(service)
    return named


async def test_an_enqueued_task_opens_one_pull_request_and_is_one_trace(
    enqueue, start_worker, settled, state, origin, collector, broker_url
):
    worker = start_worker("task")
    task_id = await enqueue(broker_url)
    row = await settled(task_id, *DONE, workers=[worker])

    assert row.status is TaskStatus.PR_OPENED and row.outcome is TaskOutcome.PASSED, row.error_message
    assert row.claimed_by.startswith("task@e2e:") and row.cost_usd > 0
    (opened,) = pull_requests(state)
    assert opened["base"] == "main" and row.pr_url.endswith(f"/pull/{opened['number']}")
    pushed = subprocess.run(
        ["git", "show", f"{opened['head']}:src/app.py"], cwd=origin, capture_output=True, text=True, check=True
    ).stdout
    assert "An empty file gives an empty dict." in pushed

    worker.stop()
    await asyncio.to_thread(telemetry.shutdown)
    named = trace_of(collector, row)
    assert named["task.run"] == ["repolace-worker"]
    assert {"stage.clone", "stage.agent", "stage.push", "stage.pr", "llm.call", "tool.call", "sandbox.run"} <= named.keys()
    logs = b"".join(collector.bodies["logs"])
    assert b"pipeline.task.claimed" in logs and str(task_id).encode() in logs
    assert SENTINEL in opened["title"] and SENTINEL in opened["body"], "the control: it went through the pipeline"
    assert SENTINEL.encode() not in b"".join(b for bodies in collector.bodies.values() for b in bodies)


async def test_a_message_delivered_twice_runs_the_task_once(enqueue, start_worker, settled, state, broker_url):
    task_id = await enqueue(broker_url)
    again = CeleryTaskPublisher(broker_url)
    assert await again.publish(task_id)
    again.close()

    worker = start_worker("task")
    row = await settled(task_id, *DONE, workers=[worker])
    await asyncio.to_thread(worker.wait_for, "worker.task.not_claimable")

    assert row.status is TaskStatus.PR_OPENED, row.error_message
    assert len(pull_requests(state)) == 1


async def test_a_lost_message_is_sent_again_and_stays_in_the_same_trace(
    enqueue, start_worker, settled, state, collector
):
    task_id = await enqueue(DEAD_BROKER)
    maintenance = start_worker("maintenance", **FAST)
    worker = start_worker("task")
    row = await settled(task_id, *DONE, workers=[worker, maintenance])

    assert row.status is TaskStatus.PR_OPENED, row.error_message
    assert len(pull_requests(state)) == 1
    worker.stop()
    maintenance.stop()
    await asyncio.to_thread(telemetry.shutdown)
    assert trace_of(collector, row)["task.run"] == ["repolace-worker"]
    assert b"tasks.oldest_queued_seconds" in b"".join(collector.bodies["metrics"])


async def test_a_killed_worker_fails_its_task_and_the_next_one_runs(
    enqueue, start_worker, settled, state, broker_url
):
    (state / "hang").touch()
    worker = start_worker("task")
    task_id = await enqueue(broker_url)
    deadline = time.monotonic() + 60
    while not (state / "hanging").exists():
        assert time.monotonic() < deadline, worker.log()[-4000:]
        await asyncio.sleep(0.1)
    row = await settled(task_id, TaskStatus.RUNNING)
    (state / "hang").unlink()

    os.kill(int(row.claimed_by.rsplit(":", 1)[1]), signal.SIGKILL)
    # The broker hands the message to the new child, which must not start the half-done task again.
    await asyncio.to_thread(worker.wait_for, "worker.task.not_claimable")
    maintenance = start_worker("maintenance", **FAST, WORKER_REAPER_STALE_SECONDS="2")
    row = await settled(task_id, *DONE, workers=[worker, maintenance])
    maintenance.stop()

    assert (row.status, row.error_message) == (TaskStatus.FAILED, "runner: abandoned")
    assert pull_requests(state) == []
    after = await settled(await enqueue(broker_url), *DONE, workers=[worker])
    assert after.status is TaskStatus.PR_OPENED, after.error_message


async def test_an_unreachable_collector_does_not_touch_the_task(enqueue, start_worker, settled, state, broker_url):
    worker = start_worker("task", TELEMETRY_OTLP_ENDPOINT="http://127.0.0.1:1")
    row = await settled(await enqueue(broker_url), *DONE, workers=[worker])

    assert row.status is TaskStatus.PR_OPENED, row.error_message
    assert len(pull_requests(state)) == 1


@pytest.mark.docker
async def test_with_the_real_sandbox(enqueue, start_worker, settled, state, broker_url):
    """The repository's own suite, run in real containers. The model is still scripted."""
    host = {"DOCKER_HOST": os.environ["DOCKER_HOST"]} if "DOCKER_HOST" in os.environ else {}
    worker = start_worker("task", E2E_SANDBOX="docker", **host)
    row = await settled(await enqueue(broker_url), *DONE, seconds=600, workers=[worker])

    assert row.status is TaskStatus.PR_OPENED, row.error_message or row.score_reason
    assert len(pull_requests(state)) == 1
