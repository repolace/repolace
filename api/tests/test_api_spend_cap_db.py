"""The install-wide daily spend cap on the enqueue path (JSON and UI): what counts, what does not,
and that two enqueues cannot both take the last slot."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from api_billing_support import settings
from api_support import FakeGithub, raw_issue, seed_repo, seed_task
from fastapi import HTTPException
from repolace_api.config import get_billing_settings
from repolace_api.spend_cap import (
    REFUSAL,
    TASK_COST_CAP_USD,
    committed_spend,
    daily_spend_cap,
    enforce_daily_spend_cap,
)
from repolace_shared.db.models import LLMCall, Task, TaskStatus
from sqlalchemy import func, select
from ui_support import SAME_ORIGIN, ui_app

pytestmark = [pytest.mark.anyio, pytest.mark.db]


def client(session_factory, cap: str) -> httpx.AsyncClient:
    """The real `daily_spend_cap` dependency, reading a cap from the settings."""
    app = ui_app(session_factory, FakeGithub(*[raw_issue(n) for n in range(1, 20)]))
    del app.dependency_overrides[daily_spend_cap]
    app.dependency_overrides[get_billing_settings] = lambda: settings(daily_spend_cap_usd=cap)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def seed_call(session, task: Task, cost: str | None, *, hours_ago: float = 1) -> None:
    session.add(
        LLMCall(
            task_id=task.id,
            stage="agent",
            provider="a-provider",
            model="a-model",
            request={},
            cost_usd=None if cost is None else Decimal(cost),
            created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        )
    )
    await session.commit()


async def finished_task(session, repo, cost: str, *, hours_ago: float = 1, number: int = 100, **overrides) -> Task:
    task = await seed_task(session, repo, issue_number=number, status=TaskStatus.COMPLETED, **overrides)
    await seed_call(session, task, cost, hours_ago=hours_ago)
    return task


async def task_count(session) -> int:
    return await session.scalar(select(func.count()).select_from(Task))


class TestWhatCounts:
    async def test_nothing_spent_and_nothing_waiting(self, db_session):
        assert await committed_spend(db_session) == (0, 0)

    async def test_only_the_last_24_hours(self, db_session):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "3.25", hours_ago=23, number=1)
        await finished_task(db_session, repo, "50", hours_ago=25, number=2)
        assert await committed_spend(db_session) == (Decimal("3.25"), 0)

    async def test_benchmark_tasks_count_for_neither(self, db_session):
        repo = await seed_repo(db_session)
        bench = {"eval_run_id": "run", "instance_id": "i", "run_index": 0}
        await finished_task(db_session, repo, "50", **bench)
        await seed_task(db_session, repo, issue_number=2, **{**bench, "run_index": 1})
        assert await committed_spend(db_session) == (0, 0)

    async def test_a_queued_and_a_running_task_reserve_what_is_left_of_their_budget(self, db_session):
        repo = await seed_repo(db_session)
        await seed_task(db_session, repo, issue_number=1)  # queued, nothing spent
        running = await seed_task(db_session, repo, issue_number=2, status=TaskStatus.RUNNING)
        await seed_call(db_session, running, "0.50")
        await seed_call(db_session, running, "0.25")
        await seed_call(db_session, running, None)  # a failed call has no price

        spent, reserved = await committed_spend(db_session)

        # What a running task has spent is counted once: it comes out of its reservation.
        assert spent == Decimal("0.75")
        assert reserved == TASK_COST_CAP_USD + (TASK_COST_CAP_USD - Decimal("0.75"))

    async def test_an_overspent_running_task_does_not_reserve_a_negative_amount(self, db_session):
        repo = await seed_repo(db_session)
        over = await seed_task(db_session, repo, issue_number=1, status=TaskStatus.RUNNING)
        await seed_call(db_session, over, "2.40")
        await seed_task(db_session, repo, issue_number=2)
        assert await committed_spend(db_session) == (Decimal("2.40"), TASK_COST_CAP_USD)

    @pytest.mark.parametrize(
        "status", [TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.PR_OPENED, TaskStatus.CONFLICTING]
    )
    async def test_a_finished_task_reserves_nothing(self, db_session, status):
        repo = await seed_repo(db_session)
        await seed_task(db_session, repo, status=status)
        assert await committed_spend(db_session) == (0, 0)


class TestJsonEnqueue:
    async def test_over_the_cap_is_a_503_and_queues_nothing(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "8.01")
        async with client(db_session_factory, "10") as c:
            response = await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": 7})
        assert response.status_code == 503
        assert response.json()["detail"] == REFUSAL
        assert response.headers["retry-after"] == "3600"
        assert await task_count(db_session) == 1

    async def test_the_refusal_names_no_amounts(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "8.4321")
        async with client(db_session_factory, "10") as c:
            response = await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": 7})
        assert "8.4321" not in response.text and "$" not in response.text

    async def test_a_task_that_exactly_fills_the_cap_is_accepted(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "8.00")
        async with client(db_session_factory, "10") as c:
            assert (await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": 7})).status_code == 201

    async def test_waiting_tasks_use_up_the_cap_before_anything_is_spent(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        async with client(db_session_factory, "10") as c:
            statuses = [
                (await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": n})).status_code for n in range(1, 7)
            ]
        assert statuses == [201] * 5 + [503]

    @pytest.mark.parametrize("off", ["", "0"])
    async def test_empty_or_zero_turns_it_off(self, db_session, db_session_factory, off):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "500")
        async with client(db_session_factory, off) as c:
            assert (await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": 7})).status_code == 201

    async def test_the_cheap_validations_come_first(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "500")
        async with client(db_session_factory, "10") as c:
            assert (await c.post(f"/repos/{repo.id}/tasks", json={"issue_number": 9999})).status_code == 404


class TestUiEnqueue:
    async def test_over_the_cap_is_shown_as_the_form_error(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "9")
        async with client(db_session_factory, "10") as c:
            response = await c.post(f"/ui/repos/{repo.id}/tasks", data={"issue_number": "7"}, headers=SAME_ORIGIN)
        assert response.status_code == 503
        assert 'id="form-error"' in response.text and "daily spending limit" in response.text
        assert await task_count(db_session) == 1

    async def test_under_the_cap_redirects(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        async with client(db_session_factory, "10") as c:
            response = await c.post(f"/ui/repos/{repo.id}/tasks", data={"issue_number": "7"}, headers=SAME_ORIGIN)
        assert response.status_code == 303


class TestConcurrency:
    async def test_a_second_enqueue_waits_for_the_first_and_then_sees_its_row(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        cap = TASK_COST_CAP_USD  # room for exactly one task
        async with db_session_factory() as first, db_session_factory() as second:
            await enforce_daily_spend_cap(first, cap)
            first.add(
                Task(
                    repo_id=repo.id,
                    issue_number=1,
                    issue_title="t",
                    issue_url="https://github.com/acme/sample/issues/1",
                    target_branch="main",
                    status=TaskStatus.QUEUED,
                )
            )
            await first.flush()
            waiting = asyncio.create_task(enforce_daily_spend_cap(second, cap))
            done, _ = await asyncio.wait({waiting}, timeout=0.5)
            assert not done, "the second check did not wait for the first transaction"

            await first.commit()
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(waiting, timeout=10)
        assert refused.value.status_code == 503

    async def test_a_refusal_releases_the_lock_at_once(self, db_session, db_session_factory):
        """The session stays open afterwards (the UI redraws its form on it), so the lock must not
        wait for it to close."""
        repo = await seed_repo(db_session)
        await finished_task(db_session, repo, "50")
        async with db_session_factory() as first, db_session_factory() as second:
            for session in (first, second):
                with pytest.raises(HTTPException):
                    await asyncio.wait_for(enforce_daily_spend_cap(session, Decimal(10)), timeout=5)

    async def test_simultaneous_requests_cannot_both_take_the_last_slot(self, db_session, db_session_factory):
        repo = await seed_repo(db_session)
        async with client(db_session_factory, "2") as c:
            responses = await asyncio.gather(
                *(c.post(f"/repos/{repo.id}/tasks", json={"issue_number": n}) for n in range(1, 5))
            )
        assert sorted(r.status_code for r in responses) == [201, 503, 503, 503]
        assert await task_count(db_session) == 1
