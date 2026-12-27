import base64
import binascii
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError
from repolace_shared import telemetry
from repolace_shared.db.models import LLMCall, RegisteredRepo, Task, TaskOutcome, TaskStatus
from repolace_shared.github.client import GithubClient
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from repolace_api.billing_limits import enforce_allowance, enqueue_owner
from repolace_api.deps import (
    GITHUB_READS,
    TASK_STARTS,
    Viewer,
    enforce_user_limit,
    get_db,
    get_github_client,
    require_same_origin,
    require_viewer,
)
from repolace_api.publisher import TaskPublisher, get_publisher
from repolace_api.redact import scrub_host_paths
from repolace_api.schemas import (
    BranchOut,
    CostEstimate,
    IssueOut,
    RepoOut,
    TaskCreated,
    TaskListItem,
    TaskPage,
)
from repolace_api.spend_cap import TASK_COST_CAP_USD, daily_spend_cap, enforce_daily_spend_cap

router = APIRouter(prefix="/repos", tags=["repos"])
log = structlog.get_logger()

#: Fewer finished tasks than this is not a distribution worth quoting.
ESTIMATE_MIN_TASKS = 5
ESTIMATE_WINDOW = 30


@contextmanager
def github_errors(repo_id: UUID) -> Iterator[None]:
    """Map a failed GitHub call to the 502 every route here answers with."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        log.error(
            "github.api.error", repo_id=str(repo_id), status_code=exc.response.status_code, url=str(exc.request.url)
        )
        raise HTTPException(status_code=502, detail="GitHub API error") from exc
    except httpx.RequestError as exc:
        log.error("github.api.unreachable", repo_id=str(repo_id), error=str(exc))
        raise HTTPException(status_code=502, detail="GitHub API unreachable") from exc
    except ValidationError as exc:
        # A payload that does not parse is GitHub's failure, not the client's.
        log.error("github.api.malformed", repo_id=str(repo_id), error=str(exc))
        raise HTTPException(status_code=502, detail="GitHub API returned an unexpected payload") from exc


async def active_repo(db: AsyncSession, repo_id: UUID, viewer: Viewer) -> RegisteredRepo:
    """The access check for everything repo-scoped. A repository the viewer may not see is the same
    404 as one that does not exist, so its existence is not disclosed."""
    repo = await db.get(RegisteredRepo, repo_id)
    if repo is None or not repo.is_active or not viewer.can_see(repo.github_repo_id):
        raise HTTPException(status_code=404, detail="repo not found")
    return repo


def require_push(viewer: Viewer, repo: RegisteredRepo) -> None:
    """Starting a task pushes a branch and opens a pull request as the App, so it needs the viewer's own
    push access on GitHub: read access must not become write access through repolace."""
    if not viewer.can_push(repo.github_repo_id):
        raise HTTPException(status_code=403, detail="starting a task needs push access to this repository on GitHub")


@router.get("", response_model=list[RepoOut])
async def list_repos(db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)) -> list[RepoOut]:
    return await list_active_repos(db, viewer)


async def visible_repos(db: AsyncSession, viewer: Viewer) -> list[RegisteredRepo]:
    """The active repositories the viewer may see."""
    query = select(RegisteredRepo).where(RegisteredRepo.is_active.is_(True))
    if viewer.repo_ids is not None:
        query = query.where(RegisteredRepo.github_repo_id.in_(viewer.repo_ids))
    return list((await db.execute(query)).scalars().all())


async def list_active_repos(db: AsyncSession, viewer: Viewer) -> list[RepoOut]:
    return [RepoOut.model_validate(row, from_attributes=True) for row in await visible_repos(db, viewer)]


@router.get("/{repo_id}/issues", response_model=list[IssueOut])
async def list_repo_issues(
    repo_id: UUID,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    viewer: Viewer = Depends(require_viewer),
) -> list[IssueOut]:
    return await fetch_issues(db, github, repo_id, viewer)


async def fetch_issues(db: AsyncSession, github: GithubClient, repo_id: UUID, viewer: Viewer) -> list[IssueOut]:
    repo = await active_repo(db, repo_id, viewer)
    enforce_user_limit(GITHUB_READS, viewer, "GitHub requests")
    with github_errors(repo_id):
        issues = await github.list_repo_open_issues(repo.installation_id, repo.owner, repo.name)

    log.info("repos.issues.fetched", repo_id=str(repo_id), count=len(issues))
    return [
        IssueOut(
            number=i.number,
            title=i.title,
            html_url=i.html_url,
            labels=i.label_names,
            author=i.user.login if i.user else None,
            created_at=i.created_at,
        )
        for i in issues
    ]


@router.get("/{repo_id}/branches", response_model=list[BranchOut])
async def list_repo_branches(
    repo_id: UUID,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    viewer: Viewer = Depends(require_viewer),
) -> list[BranchOut]:
    return await fetch_branches(db, github, repo_id, viewer)


async def fetch_branches(db: AsyncSession, github: GithubClient, repo_id: UUID, viewer: Viewer) -> list[BranchOut]:
    repo = await active_repo(db, repo_id, viewer)
    enforce_user_limit(GITHUB_READS, viewer, "GitHub requests")
    with github_errors(repo_id):
        branches = await github.list_branches(repo.installation_id, repo.owner, repo.name)
    return [BranchOut(name=b.name, default=b.name == repo.default_branch) for b in branches]


class CreateTaskRequest(BaseModel):
    """The first Pydantic request model in this codebase.

    A model is worth it for a body with validation: without one, a missing key
    surfaces as a 500 from a KeyError rather than a 422 naming the field.
    """

    issue_number: int = Field(gt=0)
    #: Defaults to the repo's default branch. The PR is opened against this.
    target_branch: str | None = None
    #: Open a PR even if the agent could not make the tests pass.
    open_pr_on_failure: bool = False


@router.post("/{repo_id}/tasks", status_code=201, response_model=TaskCreated)
async def create_task(
    request: Request,
    repo_id: UUID,
    body: CreateTaskRequest,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    publisher: TaskPublisher = Depends(get_publisher),
    owner_id: UUID | None = Depends(enqueue_owner),
    viewer: Viewer = Depends(require_viewer),
    spend_cap: Decimal | None = Depends(daily_spend_cap),
) -> TaskCreated:
    if viewer.user is not None:
        # Authenticated by the session cookie and it spends money: the same cross-site guard as the
        # UI's enqueue form. Under DEV_NO_AUTH there is no cookie to ride on.
        require_same_origin(request)
    return await enqueue_task(db, github, repo_id, body, publisher, owner_id, viewer=viewer, spend_cap=spend_cap)


async def enqueue_task(
    db: AsyncSession,
    github: GithubClient,
    repo_id: UUID,
    body: CreateTaskRequest,
    publisher: TaskPublisher,
    owner_id: UUID | None = None,
    *,
    viewer: Viewer,
    spend_cap: Decimal | None,
) -> TaskCreated:
    """Queue a task. Does not run it.

    `owner_id` is set only by callers that resolved it through `enqueue_owner` (sign-in configured and
    someone signed in); it records the owner and enforces the monthly allowance (402). None, the
    default for the benchmark runner, the CLI and an install without sign-in, means no owner and no limit.

    `spend_cap` is the install-wide daily cap from `daily_spend_cap` (503 when reached; None is no
    cap). It has no default, so a new caller cannot leave it out by accident.

    The pipeline runs in a Celery worker (or `repolace-run-task`); this endpoint
    inserts the row and publishes its id by name. Keeping it that way is what stops the API image from
    needing the retrieval stack and torch -- see CLAUDE.md, "Build phases"
    ("One host process per task").
    """
    repo = await active_repo(db, repo_id, viewer)
    require_push(viewer, repo)
    enforce_user_limit(TASK_STARTS, viewer, "task starts")

    target_branch = body.target_branch if body.target_branch is not None else repo.default_branch
    if not target_branch.strip():
        raise HTTPException(status_code=400, detail="target_branch must not be empty")
    target_branch = target_branch.strip()

    # The PR is opened against this branch much later, in another process, so a
    # typo would otherwise surface as a failed task minutes in. The default
    # branch needs no check: GitHub reported it when the repo was registered.
    if body.target_branch is not None:
        with github_errors(repo_id):
            exists = await _branch_exists(github, repo, target_branch)
        if not exists:
            raise HTTPException(
                status_code=422, detail=f"target_branch {target_branch!r} is not a branch of {repo.full_name}"
            )

    # issue_title and issue_url are NOT NULL and end up in a real PR body, so
    # they are resolved from GitHub rather than taken from the client.
    with github_errors(repo_id):
        issues = await github.list_repo_open_issues(repo.installation_id, repo.owner, repo.name)

    issue = next((i for i in issues if i.number == body.issue_number), None)
    if issue is None:
        raise HTTPException(status_code=404, detail="issue not found or not open")

    # A double click or a client retry would otherwise queue a second task, open a second PR and
    # spend a second budget on the same issue. A finished task does not block: running again after
    # a failure is the normal way to retry.
    in_flight = await db.scalar(
        select(Task.id)
        .where(
            Task.repo_id == repo.id,
            Task.issue_number == issue.number,
            Task.target_branch == target_branch,
            Task.status.in_((TaskStatus.QUEUED, TaskStatus.RUNNING)),
            Task.eval_run_id.is_(None),
        )
        .limit(1)
    )
    if in_flight is not None:
        raise HTTPException(
            status_code=409,
            detail=f"issue #{issue.number} already has a task queued or running for {target_branch!r}",
        )

    if owner_id is not None:
        await enforce_allowance(db, owner_id)
    # Last, so the install-wide lock it takes is held only across the insert.
    await enforce_daily_spend_cap(db, spend_cap)

    # The root of the task's trace. Only here, once every refusal is behind us: a refused request starts no task.
    with telemetry.span("task.enqueue") as span:
        task = Task(
            user_id=owner_id,
            repo_id=repo.id,
            issue_number=issue.number,
            issue_title=issue.title,
            issue_body=issue.body,
            issue_url=issue.html_url,
            target_branch=target_branch,
            status=TaskStatus.QUEUED,
            open_pr_on_failure=body.open_pr_on_failure,
            traceparent=span.traceparent,
        )
        db.add(task)
        await db.commit()
        span.set({"task.id": str(task.id)})
        # After the commit, and never fatal: the row is `queued`, which is what the sweeper republishes.
        await publisher.publish(task.id)

    log.info(
        "repos.task.queued",
        repo_id=str(repo_id),
        task_id=str(task.id),
        issue_number=issue.number,
        target_branch=task.target_branch,
    )
    return TaskCreated.model_validate(task, from_attributes=True)


async def _branch_exists(github: GithubClient, repo: RegisteredRepo, name: str) -> bool:
    branches = await github.list_branches(repo.installation_id, repo.owner, repo.name)
    if name in {b.name for b in branches}:
        return True
    if not getattr(branches, "truncated", False):
        return False
    # The listing hit its page cap, so absence from it proves nothing.
    if any(part in ("", ".", "..") for part in name.split("/")):
        return False
    return await github.branch_exists(repo.installation_id, repo.owner, repo.name, name)


def encode_cursor(created_at: datetime, task_id: UUID) -> str:
    raw = f"{created_at.astimezone(UTC).isoformat()}|{task_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, task_id = raw.split("|")
        created_at = datetime.fromisoformat(stamp)
        if created_at.tzinfo is None:
            raise ValueError("naive timestamp")
        return created_at, UUID(task_id)
    except (ValueError, binascii.Error) as exc:  # UnicodeDecodeError is a ValueError
        raise HTTPException(status_code=422, detail="malformed cursor") from exc


def _usd(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(round(value, 4)))


@router.get("/{repo_id}/tasks/estimate", response_model=CostEstimate)
async def estimate_task_cost(
    repo_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)
) -> CostEstimate:
    return await compute_estimate(db, repo_id, viewer)


async def compute_estimate(db: AsyncSession, repo_id: UUID, viewer: Viewer) -> CostEstimate:
    """p50 and p90 of what a task on this repo has cost, with the basis named.

    1. `repo`: the last 30 priced, non-benchmark tasks of this repo, if there
       are at least 5.
    2. `model`: otherwise the last 30 priced, non-benchmark tasks, on any repo the viewer can see,
       whose most recent `llm_calls` row used the same model as this repo's most
       recent task that has one, if there are at least 5. The same window as
       `repo`: the pool grows with the whole system's history, and the figure
       should describe how tasks cost now, not the average of all time.
    3. `none`: otherwise no numbers, only the per-task cap as an upper bound.
    """
    await active_repo(db, repo_id, viewer)

    async def percentiles(where: list) -> tuple[int, Decimal | None, Decimal | None]:
        # `id` breaks ties between tasks created in the same instant, so "the latest 30" is one set, and it
        # matches the order of `ix_tasks_repo_created_id`.
        costs = (
            select(Task.cost_usd)
            .where(Task.cost_usd.is_not(None), Task.eval_run_id.is_(None), *where)
            .order_by(Task.created_at.desc(), Task.id.desc())
            .limit(ESTIMATE_WINDOW)
        )
        sub = costs.subquery()
        row = (
            await db.execute(
                select(
                    func.count(sub.c.cost_usd),
                    func.percentile_cont(0.5).within_group(sub.c.cost_usd),
                    func.percentile_cont(0.9).within_group(sub.c.cost_usd),
                )
            )
        ).one()
        return row[0], _usd(row[1]), _usd(row[2])

    n, p50, p90 = await percentiles([Task.repo_id == repo_id])
    if n >= ESTIMATE_MIN_TASKS:
        return CostEstimate(basis="repo", n=n, p50_usd=p50, p90_usd=p90, upper_bound_usd=TASK_COST_CAP_USD)

    # The model of the latest call of each product task. Benchmark tasks are
    # excluded here, not only from the cost pool: a bench sweep on another model
    # must not choose which model this repo's estimate is quoted for.
    latest_call = (
        select(LLMCall.task_id, LLMCall.model)
        .join(Task, Task.id == LLMCall.task_id)
        .where(Task.eval_run_id.is_(None))
        .distinct(LLMCall.task_id)
        .order_by(LLMCall.task_id, LLMCall.created_at.desc())
        .subquery()
    )
    model = (
        await db.execute(
            select(latest_call.c.model)
            .join(Task, Task.id == latest_call.c.task_id)
            .where(Task.repo_id == repo_id)
            .order_by(Task.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if model is not None:
        same_model = select(latest_call.c.task_id).where(latest_call.c.model == model)
        pool = [Task.id.in_(same_model)]
        if viewer.repo_ids is not None:
            # Only tasks on repositories this viewer can see: the pool spans repositories, and its
            # count and percentiles describe them.
            visible = select(RegisteredRepo.id).where(RegisteredRepo.github_repo_id.in_(viewer.repo_ids))
            pool.append(Task.repo_id.in_(visible))
        n, p50, p90 = await percentiles(pool)
        if n >= ESTIMATE_MIN_TASKS:
            return CostEstimate(basis="model", n=n, p50_usd=p50, p90_usd=p90, upper_bound_usd=TASK_COST_CAP_USD)

    return CostEstimate(basis="none", n=n, p50_usd=None, p90_usd=None, upper_bound_usd=TASK_COST_CAP_USD)


@router.get("/{repo_id}/tasks", response_model=TaskPage)
async def list_repo_tasks(
    repo_id: UUID,
    status: TaskStatus | None = None,
    outcome: TaskOutcome | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(description="Opaque token from a previous page's next_cursor.")] = None,
    include_benchmark: bool = False,
    db: AsyncSession = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> TaskPage:
    """Newest first. Shows status and outcome separately -- they answer different questions.

    A task can read `pr_opened` and still be unscored: status is how far the
    pipeline got, outcome is whether the issue was actually fixed. Benchmark
    rows are hidden unless asked for.
    """
    return await query_task_page(
        db,
        repo_id,
        viewer=viewer,
        status=status,
        outcome=outcome,
        limit=limit,
        cursor=cursor,
        include_benchmark=include_benchmark,
    )


#: What `TaskListItem` is built from. `is_benchmark` is derived from `eval_run_id`.
_LIST_COLUMNS = [name for name in TaskListItem.model_fields if name != "is_benchmark"] + ["eval_run_id"]


async def query_task_page(
    db: AsyncSession,
    repo_id: UUID,
    *,
    viewer: Viewer,
    status: TaskStatus | None = None,
    outcome: TaskOutcome | None = None,
    unscored: bool = False,
    limit: int = 50,
    cursor: str | None = None,
    include_benchmark: bool = False,
) -> TaskPage:
    """The list query behind both the JSON route and the HTML pages.

    `unscored` selects `outcome IS NULL` (the UI's filter; the JSON route does
    not expose it). A benchmark row's `error_message` is nulled here, because it
    can carry sandbox output, and `include_benchmark=true` is the way to see it.
    """
    await active_repo(db, repo_id, viewer)
    position = decode_cursor(cursor) if cursor is not None else None

    # Not the whole row: patch_diff and issue_body can be large and the list shows neither.
    columns = [getattr(Task, name) for name in _LIST_COLUMNS]
    query = select(Task).options(load_only(*columns)).where(Task.repo_id == repo_id)
    if status is not None:
        query = query.where(Task.status == status)
    if outcome is not None:
        query = query.where(Task.outcome == outcome)
    elif unscored:
        query = query.where(Task.outcome.is_(None))
    if not include_benchmark:
        query = query.where(Task.eval_run_id.is_(None))
    if position is not None:
        query = query.where(tuple_(Task.created_at, Task.id) < tuple_(*position))
    # One extra row says whether there is a next page without a COUNT.
    rows = (await db.execute(query.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit + 1))).scalars().all()

    page = rows[:limit]
    next_cursor = encode_cursor(page[-1].created_at, page[-1].id) if len(rows) > limit else None
    return TaskPage(items=[list_item(r) for r in page], next_cursor=next_cursor)


def list_item(row: Task) -> TaskListItem:
    """A list item from a (possibly `load_only`) task row: a benchmark task's error text withheld, a
    product task's with host paths scrubbed (`repolace_api.redact`)."""
    values = {name: getattr(row, name) for name in TaskListItem.model_fields if name != "is_benchmark"}
    is_benchmark = row.eval_run_id is not None
    values["error_message"] = None if is_benchmark else scrub_host_paths(values["error_message"])
    return TaskListItem(**values, is_benchmark=is_benchmark)


async def running_costs(db: AsyncSession, task_ids: list[UUID]) -> dict[UUID, Decimal]:
    """`SUM(llm_calls.cost_usd)` per task, for the rows that show "so far". One query for all of them."""
    if not task_ids:
        return {}
    rows = await db.execute(
        select(LLMCall.task_id, func.sum(LLMCall.cost_usd)).where(LLMCall.task_id.in_(task_ids)).group_by(LLMCall.task_id)
    )
    return {task_id: total for task_id, total in rows if total is not None}
