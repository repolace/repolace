from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from repolace_shared.db.models import LLMCall, RegisteredRepo, Task, TaskStage, TaskStatus, TaskTestRun
from sqlalchemy import exists, func, intersect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from repolace_api.deps import Viewer, get_db, require_viewer
from repolace_api.redact import scrub_host_paths
from repolace_api.schemas import StageOut, TaskDetail, TestRunSummary
from repolace_api.traces import trace_id_of

router = APIRouter(prefix="/tasks", tags=["tasks"])

_NOT_COPIED = {"attempts", "stages", "test_runs", "repo_full_name", "cost_so_far_usd", "is_benchmark"}

#: A task in one of these states is polled every few seconds by the detail page.
_LIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
#: Unbounded text that only a finished task has: the pipeline writes both in the UPDATE that ends it. They are
#: left out of the row load and read separately, once, for a task that is not live -- see `load_task_detail`.
_TERMINAL_TEXT = ("patch_diff", "score_reason")

#: Oracle material on a benchmark task: see `load_task_detail`.
BENCHMARK_SCRUBBED_FIELDS = (
    "score_reason",
    "patch_diff",
    "changed_files",
    "error_message",
    "test_edit_justification",
)


@router.get("/{task_id}", response_model=TaskDetail)
async def get_task(
    task_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)
) -> TaskDetail:
    detail = await load_task_detail(db, task_id, viewer)
    if detail is None:
        raise HTTPException(status_code=404, detail="task not found")
    return detail


async def load_task_detail(db: AsyncSession, task_id: UUID, viewer: Viewer) -> TaskDetail | None:
    """The one place a task's detail is assembled: the JSON route and the HTML pages both call it.

    Benchmark scrubbing happens here, so no caller can forget it, and so does the access check: a task
    whose repository the viewer may not see is None, the same as a task that does not exist.

    The detail page polls this while a task runs, so the row is loaded **without** `patch_diff`,
    `score_reason` and `issue_body` (large, and the last is not in `TaskDetail` at all). The first two are
    read in a second query only when the task is no longer live, and never for a benchmark task, whose copy
    is scrubbed anyway. A live task has neither value (they are written when it ends), so the response is
    the same as when the whole row was loaded.
    """
    task = (
        await db.execute(
            select(Task)
            .where(Task.id == task_id)
            .options(*(defer(getattr(Task, name), raiseload=True) for name in (*_TERMINAL_TEXT, "issue_body")))
        )
    ).scalar_one_or_none()
    if task is None:
        return None
    terminal_text: dict[str, str | None] = dict.fromkeys(_TERMINAL_TEXT)
    if task.status not in _LIVE and task.eval_run_id is None:
        row = (await db.execute(select(Task.patch_diff, Task.score_reason).where(Task.id == task_id))).one_or_none()
        if row is None:  # deleted between the two reads: the same answer as a task that was never there
            return None
        terminal_text = dict(zip(_TERMINAL_TEXT, row, strict=True))
    repo = await db.get(RegisteredRepo, task.repo_id)
    assert repo is not None  # the foreign key is NOT NULL with ON DELETE CASCADE
    if not viewer.can_see(repo.github_repo_id):
        return None

    stages = (
        (await db.execute(select(TaskStage).where(TaskStage.task_id == task_id).order_by(TaskStage.started_at)))
        .scalars()
        .all()
    )
    # Counted in SQL: the raw sets hold every node id of the suite, and the
    # detail view needs neither the ids nor the transfer.
    run = TaskTestRun
    runs = (
        await db.execute(
            select(
                run.attempt,
                func.cardinality(run.passed),
                func.cardinality(run.failed),
                func.cardinality(run.xfailed),
                func.cardinality(run.skipped),
                func.cardinality(run.collect_failures),
                run.error.is_not(None),
                run.duration_seconds,
            )
            .where(run.task_id == task_id)
            .order_by(run.attempt)
        )
    ).all()
    summaries = [
        TestRunSummary(
            attempt=r[0],
            passed=r[1],
            failed=r[2],
            xfailed=r[3],
            skipped=r[4],
            collect_failures=r[5],
            error=r[6],
            duration_seconds=r[7],
        )
        for r in runs
    ]
    copied = {
        name: getattr(task, name)
        for name in TaskDetail.model_fields
        if name not in _NOT_COPIED and name not in _TERMINAL_TEXT
    }
    copied.update(terminal_text)
    stage_out = [StageOut.model_validate(s, from_attributes=True) for s in stages]
    cost_so_far: Decimal | None = None
    if task.cost_usd is None and task.status in _LIVE:
        # Derived from the call log: the terminal write has not happened yet.
        cost_so_far = (
            await db.execute(select(func.sum(LLMCall.cost_usd)).where(LLMCall.task_id == task_id))
        ).scalar_one_or_none()
    if task.eval_run_id is not None:
        # Oracle material. A benchmark task's score sentence can name hidden
        # test ids, its diff and files are the agent's answer, and stage and
        # task errors carry sandbox output. The UI hides benchmark rows from the
        # list; this closes the by-id route. Status, outcome, stop reason, cost,
        # attempts and timings stay.
        for name in BENCHMARK_SCRUBBED_FIELDS:
            copied[name] = None
        for stage in stage_out:
            stage.error = None
    else:
        # Error text is stored as the pipeline wrote it and can name the worker's filesystem.
        copied["error_message"] = scrub_host_paths(copied.get("error_message"))
        for stage in stage_out:
            stage.error = scrub_host_paths(stage.error)
    return TaskDetail(
        **copied,
        repo_full_name=repo.full_name,
        cost_so_far_usd=cost_so_far,
        is_benchmark=task.eval_run_id is not None,
        attempts=max((s.attempt for s in summaries), default=0),
        stages=stage_out,
        test_runs=summaries,
    )


# --------------------------------------------------------------------------- what only the HTML task page shows
#
# These functions take the `TaskDetail` that `load_task_detail` returned, so a caller has already passed the
# access check. No result is a field of `TaskDetail`: the JSON API does not carry them.

#: How many test names the task page lists.
NOW_PASSING_LIMIT = 10


@dataclass(frozen=True)
class NowPassing:
    names: tuple[str, ...] = ()
    total: int = 0


@dataclass(frozen=True)
class AgentCalls:
    #: Model calls of the `agent` stage that returned an answer: the page's "Agent steps".
    steps: int = 0
    #: The model ids those calls used, first used first (a fallback adds a second).
    models: tuple[str, ...] = ()


async def load_agent_calls(db: AsyncSession, detail: TaskDetail) -> AgentCalls:
    """Counted in SQL: `llm_calls.request` and `response` hold repository source and are never read here."""
    rows = (
        await db.execute(
            select(LLMCall.model, func.count())
            .where(LLMCall.task_id == detail.id, LLMCall.stage == "agent", LLMCall.error.is_(None))
            .group_by(LLMCall.model)
            .order_by(func.min(LLMCall.created_at), LLMCall.model)
        )
    ).all()
    return AgentCalls(steps=sum(n for _, n in rows), models=tuple(model for model, _ in rows))


async def load_trace_id(db: AsyncSession, detail: TaskDetail) -> str | None:
    """The trace of a finished product task, or None. Same condition in the query as `load_now_passing`."""
    return trace_id_of(
        await db.scalar(
            select(Task.traceparent).where(
                Task.id == detail.id, Task.eval_run_id.is_(None), Task.status.not_in(_LIVE)
            )
        )
    )


async def load_now_passing(db: AsyncSession, detail: TaskDetail) -> NowPassing:
    """The tests that failed (or xfailed) before any change and pass in the last scored attempt.

    **Node ids are shown only for a finished product task.** On a benchmark task they can name the hidden
    tests, so the condition is in the query itself (`eval_run_id IS NULL`, status not live): a caller that
    passes the wrong task still gets nothing.
    """
    run = TaskTestRun
    allowed = exists(
        select(Task.id).where(Task.id == detail.id, Task.eval_run_id.is_(None), Task.status.not_in(_LIVE))
    )
    last_attempt = (
        select(func.max(run.attempt)).where(run.task_id == detail.id, run.attempt >= 1).scalar_subquery()
    )
    passing = select(func.unnest(run.passed).label("node_id")).where(
        run.task_id == detail.id, run.attempt == last_attempt, allowed
    )
    red_before = select(func.unnest(func.array_cat(run.failed, run.xfailed))).where(
        run.task_id == detail.id, run.attempt == 0
    )
    both = intersect(passing, red_before).subquery()
    rows = (
        await db.execute(
            select(both.c.node_id, func.count().over()).order_by(both.c.node_id).limit(NOW_PASSING_LIMIT)
        )
    ).all()
    return NowPassing(names=tuple(r[0] for r in rows), total=rows[0][1] if rows else 0)
