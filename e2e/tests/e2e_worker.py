"""The real Celery worker with the four outside services replaced. Run as `celery -A e2e_worker worker`.

Real: the broker, the prefork pool, the task body, the pipeline, the agent, the gateway client, git and
Postgres. Fake: the model, GitHub, the embedding model and (unless E2E_SANDBOX=docker) the sandbox. The fakes
answer from what they are shown and keep no count, so one worker can run any number of tasks.

`repolace_worker.tasks` looks its resources up inside the child, so patching them here, before the fork, is
enough and no production code knows about it.
"""

import asyncio
import dataclasses
import functools
import json
import os
from pathlib import Path

import pytest
from pipeline_llm_support import (
    FIXED,
    GREEN_AFTER,
    RED_BASELINE,
    ScriptedProvider,
    call,
    happy_script,
    make_client,
    reply,
)
from pipeline_support import FakeGithubClient
from repolace_pipeline import resources
from repolace_shared.db.session import create_engine, create_session_factory
from repolace_shared.git import task_workspace
from repolace_worker.celery_app import celery_app as app  # noqa: F401 -- what `-A` looks for
from retrieval.testing import install_fake_embedder
from verify.backends.docker import DockerBackend
from verify.testing import FakeBackend

#: Text no span, metric or exported log line may carry; planted in everything untrusted.
SENTINEL = "ZQSENTINELZQ"
STATE = Path(os.environ["E2E_STATE"])


class RecordingGithub(FakeGithubClient):
    """Writes each pull request to a file, because the test is in another process."""

    async def create_pull_request(self, *args, **kwargs):
        opened = await super().create_pull_request(*args, **kwargs)
        with (STATE / "pull_requests.jsonl").open("a") as out:
            out.write(json.dumps(self.pull_requests[-1]) + "\n")
        return opened


class ReadingBackend(FakeBackend):
    """The suite's result depends on whether the tree holds the fix."""

    async def run_tests(self, env, source_dir, results_dir, spec, *, container_name):
        fixed = FIXED in (source_dir / "src" / "app.py").read_text()
        result = GREEN_AFTER if fixed else RED_BASELINE
        # Red before and after: neither fixed nor silenced, so it changes nothing but what could leak.
        return dataclasses.replace(
            result, stdout_tail=SENTINEL, failed=(*result.failed, f"tests/test_x.py::{SENTINEL}")
        )


async def scripted_model(**request):
    """The reply for this point in the conversation. While `hang` exists it never comes."""
    if (STATE / "hang").exists():
        (STATE / "hanging").touch()
        await asyncio.sleep(3600)
    script = [
        reply(call("read_file", path=f"{SENTINEL}.py"), content=SENTINEL),
        *happy_script()[:-1],
        reply(call("submit", summary=f"{SENTINEL} summary")),
    ]
    turn = sum(message["role"] == "assistant" for message in request["messages"])
    return await ScriptedProvider([script[turn]])(**request)


async def build_resources(settings, agent_kind):
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    backend = DockerBackend() if os.environ.get("E2E_SANDBOX") == "docker" else ReadingBackend()
    return resources.Resources(settings, engine, factory, RecordingGithub(), backend, {}, make_client(factory, scripted_model))


real_task_options = resources.task_options


def task_options(settings):
    return {
        **real_task_options(settings),
        "workspace_factory": functools.partial(
            task_workspace, clone_url=os.environ["E2E_ORIGIN_URL"], parent_dir=settings.workspace_parent_dir
        ),
        "embedder_warmup": lambda: None,
    }


resources.build_resources = build_resources
resources.task_options = task_options
install_fake_embedder(pytest.MonkeyPatch())
