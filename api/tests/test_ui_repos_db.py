"""The repositories page: each repository's last product task, the search box, and the order of the rows."""

import re
from html import unescape

import pytest
from api_support import seed_repo, seed_task
from repolace_api.ui import STATIC_DIR
from repolace_api.ui.router import latest_tasks
from repolace_api.ui.views import REPO_TASK_WORDS
from repolace_shared.db.models import TaskStatus
from ui_support import at, ui_client

pytestmark = [pytest.mark.anyio, pytest.mark.db]

BENCH = {"eval_run_id": "run", "instance_id": "i", "run_index": 0}


async def listing(session_factory) -> str:
    async with ui_client(session_factory) as client:
        return (await client.get("/ui/repos")).text


def rows(html: str) -> dict[str, str]:
    """Each row's markup by repository name, in page order."""
    return {
        unescape(name): body
        for name, body in re.findall(r'<li class="repo" data-repo-name="([^"]+)">(.*?)</li>', html, flags=re.DOTALL)
    }


def text_of(markup: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", markup)).split())


async def second_repo(db_session, number: int, name: str, **overrides):
    return await seed_repo(db_session, github_repo_id=number, name=name, full_name=f"acme/{name}", **overrides)


class TestLatestTask:
    async def test_it_is_the_newest_task_of_each_repository(self, db_session, db_session_factory):
        one = await seed_repo(db_session)
        two = await second_repo(db_session, 100, "two")
        empty = await second_repo(db_session, 101, "empty")
        await seed_task(db_session, one, issue_number=3, status=TaskStatus.PR_OPENED, created_at=at(10))
        await seed_task(db_session, one, issue_number=2, status=TaskStatus.FAILED, created_at=at(5))
        await seed_task(db_session, two, issue_number=9, status=TaskStatus.RUNNING, created_at=at(1))
        async with db_session_factory() as session:
            found = await latest_tasks(session, [one.id, two.id, empty.id])
        assert {k: (v.issue_number, v.status) for k, v in found.items()} == {
            one.id: (3, TaskStatus.PR_OPENED),
            two.id: (9, TaskStatus.RUNNING),
        }

    async def test_a_repository_that_was_not_asked_for_is_not_read(self, db_session, db_session_factory):
        asked = await seed_repo(db_session)
        other = await second_repo(db_session, 100, "other")
        await seed_task(db_session, other, issue_number=4)
        async with db_session_factory() as session:
            assert await latest_tasks(session, [asked.id]) == {}
            assert await latest_tasks(session, []) == {}

    async def test_benchmark_tasks_are_not_the_last_task(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        only_bench = await second_repo(db_session, 100, "bench")
        await seed_task(db_session, repo, issue_number=1, status=TaskStatus.PR_OPENED, created_at=at(0))
        await seed_task(db_session, repo, issue_number=777, status=TaskStatus.FAILED, created_at=at(9), **BENCH)
        await seed_task(db_session, only_bench, issue_number=888, **{**BENCH, "run_index": 1})
        html = await listing(db_session_factory)
        page = rows(html)
        assert "Last task: issue #1, pull request opened" in text_of(page["acme/sample"])
        assert "No tasks yet" in text_of(page["acme/bench"])
        assert "repo-pill" not in page["acme/bench"]
        assert "777" not in text_of(html) and "888" not in text_of(html)


class TestRows:
    async def test_every_status_has_a_pill_and_a_sentence(self, db_session, db_session_factory):
        assert set(REPO_TASK_WORDS) == set(TaskStatus)
        for i, status in enumerate(TaskStatus):
            repo = await second_repo(db_session, 200 + i, f"r{i}")
            await seed_task(db_session, repo, issue_number=10 + i, status=status)
        page = rows(await listing(db_session_factory))
        for i, status in enumerate(TaskStatus):
            pill, ending = REPO_TASK_WORDS[status]
            row = page[f"acme/r{i}"]
            assert f"Last task: issue #{10 + i}, {ending}" in text_of(row)
            assert re.search(rf'<span class="repo-pill p-{status.value}">.*?</span>{pill}</span>', row)

    async def test_new_task_is_filled_once_a_repository_has_tasks_and_outlined_before(
        self, db_session, db_session_factory
    ):
        used = await seed_repo(db_session)
        fresh = await second_repo(db_session, 100, "fresh")
        await seed_task(db_session, used)
        html = await listing(db_session_factory)
        assert f'<a class="btn btn-primary" href="/ui/repos/{used.id}/tasks/new">New task' in html
        assert f'<a class="btn" href="/ui/repos/{fresh.id}/tasks/new">New task' in html

    async def test_every_row_keeps_the_task_list_link_the_branch_and_the_private_tag(
        self, db_session, db_session_factory
    ):
        repo = await seed_repo(db_session, private=True, default_branch="trunk")
        row = rows(await listing(db_session_factory))["acme/sample"]
        assert f'<a class="repo-name" href="/ui/repos/{repo.id}/tasks">acme/sample</a>' in row
        assert f'<a class="repo-all" href="/ui/repos/{repo.id}/tasks">All tasks' in row
        assert "Default branch trunk" in text_of(row)
        assert '<span class="tag">private</span>' in row

    async def test_rows_are_sorted_by_name_ignoring_case(self, db_session, db_session_factory):
        for number, name in enumerate(("zebra", "Mango", "apple"), start=300):
            await second_repo(db_session, number, name)
        assert list(rows(await listing(db_session_factory))) == ["acme/apple", "acme/Mango", "acme/zebra"]


class TestPageHead:
    async def test_the_subtitle_counts_the_repositories_and_there_is_no_breadcrumb_row(
        self, db_session, db_session_factory
    ):
        await seed_repo(db_session)
        await second_repo(db_session, 100, "two")
        html = await listing(db_session_factory)
        assert "2 connected through your GitHub App" in html
        assert "subbar" not in html

    async def test_other_pages_keep_the_breadcrumb_row_and_its_new_task_action(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        async with ui_client(db_session_factory) as client:
            html = (await client.get(f"/ui/repos/{repo.id}/tasks")).text
        subbar = html[html.index('class="subbar wrap"') : html.index("<main ")]
        assert f'href="/ui/repos/{repo.id}/tasks/new"' in subbar

    async def test_the_search_box_is_labelled_and_filtering_is_done_by_the_static_script(
        self, db_session, db_session_factory
    ):
        await seed_repo(db_session)
        html = await listing(db_session_factory)
        assert re.search(r'<label class="repo-find" hidden>Find a repository<input type="search" id="repo-search"', html)
        assert '<p class="card repo-none" id="repo-none" hidden>No repository matches that search.</p>' in html
        script = (STATIC_DIR / "ui.js").read_text()
        assert all(name in script for name in ('"repo-search"', '"repo-list"', '"repo-none"', "data-repo-name"))

    async def test_with_no_repositories_there_is_no_search_box(self, db_session_factory):
        html = await listing(db_session_factory)
        assert "0 connected through your GitHub App" in html and 'id="repo-search"' not in html
