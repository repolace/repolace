"""The task page's "Was failing, now passes" card, the one place test names are shown.

Node ids can name a benchmark instance's hidden tests, so the rule is: shown only on the HTML page of a
finished task with `eval_run_id IS NULL`, after the access check. Never on a benchmark task, never in JSON.
"""

from decimal import Decimal

import pytest
from api_support import capture_sql, seed_repo, seed_task
from repolace_api.deps import ALL_ACCESS, Viewer, require_viewer
from repolace_api.routes.tasks import NOW_PASSING_LIMIT, load_now_passing, load_task_detail
from repolace_shared.db.models import TaskOutcome, TaskStatus, TaskTestRun
from ui_support import seed_call, ui_app, ui_client

pytestmark = [pytest.mark.anyio, pytest.mark.db]

CARD = "Was failing, now passes"
FIXED = "tests/test_secret.py::test_SENTINEL_fixed"
XFIXED = "tests/test_secret.py::test_SENTINEL_xfail_fixed"
STILL_RED = "tests/test_secret.py::test_SENTINEL_still_red"
ALWAYS_GREEN = "tests/test_secret.py::test_SENTINEL_always_green"


async def runs(session, task, *attempts: dict, baseline: dict | None = None):
    base = baseline or {"passed": [ALWAYS_GREEN], "failed": [FIXED, STILL_RED], "xfailed": [XFIXED]}
    for number, sets in enumerate((base, *attempts)):
        session.add(TaskTestRun(task_id=task.id, attempt=number, commit_sha="a" * 40, duration_seconds=Decimal(1), **sets))
    await session.commit()


GOOD = {"passed": [ALWAYS_GREEN, FIXED, XFIXED], "failed": [STILL_RED]}


async def every_surface(session_factory, repo, task) -> dict[str, str]:
    paths = {
        "page": f"/ui/tasks/{task.id}",
        "live": f"/ui/tasks/{task.id}/live",
        "row": f"/ui/tasks/{task.id}/row",
        "list": f"/ui/repos/{repo.id}/tasks?benchmark=1",
        "json": f"/tasks/{task.id}",
        "json_list": f"/repos/{repo.id}/tasks?include_benchmark=true",
    }
    async with ui_client(session_factory) as client:
        return {name: (await client.get(path)).text for name, path in paths.items()}


class TestProductTask:
    async def test_the_page_and_its_fragment_list_exactly_the_tests_that_turned_green(
        self, db_session, db_session_factory
    ):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.PR_OPENED, outcome=TaskOutcome.PASSED)
        await runs(db_session, task, GOOD)

        seen = await every_surface(db_session_factory, repo, task)

        for name in ("page", "live"):
            assert CARD in seen[name], name
            assert FIXED in seen[name] and XFIXED in seen[name], name
            assert STILL_RED not in seen[name] and ALWAYS_GREEN not in seen[name], name

    async def test_the_json_never_carries_a_test_name(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.PR_OPENED, outcome=TaskOutcome.PASSED)
        await runs(db_session, task, GOOD)

        seen = await every_surface(db_session_factory, repo, task)

        for name in ("json", "json_list", "row", "list"):
            assert "SENTINEL" not in seen[name] and "test_secret" not in seen[name], name
        assert '"test_runs"' in seen["json"]  # the control: this is the full detail, not an error body

    async def test_only_the_last_scored_attempt_counts(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.COMPLETED, outcome=TaskOutcome.FAILED)
        await runs(db_session, task, GOOD, {"passed": [ALWAYS_GREEN], "failed": [FIXED, STILL_RED]})

        html = (await every_surface(db_session_factory, repo, task))["page"]

        assert CARD not in html and "SENTINEL" not in html  # a later attempt broke it again: no card at all

    async def test_there_is_no_card_without_a_scored_attempt(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.FAILED)
        await runs(db_session, task)

        assert CARD not in (await every_surface(db_session_factory, repo, task))["page"]

    @pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.RUNNING])
    async def test_a_live_task_shows_none(self, db_session, db_session_factory, status):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=status)
        await runs(db_session, task, GOOD)

        seen = await every_surface(db_session_factory, repo, task)

        for name, body in seen.items():
            assert "SENTINEL" not in body, name

    async def test_the_list_is_capped_and_says_how_many_are_left_out(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.COMPLETED)
        ids = [f"tests/test_many.py::t{i:02d}" for i in range(NOW_PASSING_LIMIT + 7)]
        await runs(db_session, task, {"passed": ids}, baseline={"failed": ids})

        html = (await every_surface(db_session_factory, repo, task))["page"]

        assert sum(1 for i in ids if i in html) == NOW_PASSING_LIMIT
        assert "and 7 more" in html

    async def test_a_hostile_test_name_is_escaped(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.COMPLETED)
        hostile = 'tests/t.py::t[<script>alert("x")</script><img src=x>]'
        await runs(db_session, task, {"passed": [hostile]}, baseline={"failed": [hostile]})

        html = (await every_surface(db_session_factory, repo, task))["page"]

        assert CARD in html and "&lt;script&gt;" in html
        assert "<script>" not in html and "<img" not in html


class TestBenchmarkTask:
    async def test_no_page_and_no_json_shows_a_test_name(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(
            db_session, repo, status=TaskStatus.PR_OPENED, outcome=TaskOutcome.PASSED,
            eval_run_id="r", instance_id="i", run_index=0,
        )
        await runs(db_session, task, GOOD)
        await seed_call(db_session, task, "0.10")

        seen = await every_surface(db_session_factory, repo, task)

        for name, body in seen.items():
            assert "SENTINEL" not in body and "test_secret" not in body, name
            assert CARD not in body, name
        assert "The diff of a benchmark task is withheld here." in seen["page"]

    async def test_the_query_itself_refuses_whatever_the_caller_believes(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.COMPLETED, eval_run_id="r", instance_id="i", run_index=0)
        await runs(db_session, task, GOOD)

        async with db_session_factory() as session:
            detail = await load_task_detail(session, task.id, ALL_ACCESS)
            lied = detail.model_copy(update={"is_benchmark": False})
            found = await load_now_passing(session, lied)

        assert found.names == () and found.total == 0


class TestAccess:
    async def test_a_viewer_without_the_repository_gets_the_404_and_no_name_is_read(
        self, db_session, db_session_factory, db_engine
    ):
        import httpx

        repo = await seed_repo(db_session)
        task = await seed_task(db_session, repo, status=TaskStatus.COMPLETED)
        await runs(db_session, task, GOOD)
        app = ui_app(db_session_factory)
        app.dependency_overrides[require_viewer] = lambda: Viewer(
            user=None, repo_ids=frozenset(), push_repo_ids=frozenset()
        )

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with capture_sql(db_engine) as seen:
                for path in (f"/ui/tasks/{task.id}", f"/ui/tasks/{task.id}/live"):
                    response = await client.get(path)
                    assert response.status_code == 404
                    assert "SENTINEL" not in response.text

        assert seen
        assert not any("unnest" in sql.lower() or "llm_calls" in sql for sql, _ in seen)
