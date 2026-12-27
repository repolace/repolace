"""HTML routes. Thin: each calls the query function the JSON route calls, then renders.

There is no HTTP round trip to our own API and no second copy of a query, so a
change to a JSON response cannot leave the pages behind.
"""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import ValidationError
from repolace_shared.db.models import (
    AGENT_STOP_REASONS,
    RegisteredRepo,
    Subscription,
    Task,
    TaskOutcome,
    TaskStatus,
    User,
)
from repolace_shared.github.client import GithubClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from repolace_api.billing_limits import (
    UNSETTLED_STATUSES,
    allowance_for,
    enqueue_owner,
    plan_for_user,
    tasks_started_this_month,
)
from repolace_api.config import BillingSettings, UiSettings, get_billing_settings
from repolace_api.deps import Viewer, get_db, get_github_client, optional_user, require_viewer
from repolace_api.publisher import TaskPublisher, get_publisher
from repolace_api.routes.repos import (
    _LIST_COLUMNS,
    TASK_COST_CAP_USD,
    CreateTaskRequest,
    active_repo,
    compute_estimate,
    enqueue_task,
    fetch_branches,
    fetch_issues,
    list_item,
    query_task_page,
    require_push,
    visible_repos,
)
from repolace_api.routes.tasks import load_agent_calls, load_now_passing, load_task_detail, load_trace_id
from repolace_api.schemas import IssueOut, RepoOut, TaskDetail
from repolace_api.spend_cap import daily_spend_cap
from repolace_api.traces import TraceReader, TraceUnavailable
from repolace_api.ui import format as fmt
from repolace_api.ui.security import same_origin
from repolace_api.ui.timeline import build_timeline
from repolace_api.ui.views import (
    LIVE_STATUSES,
    OUTCOME_FILTERS,
    POLL,
    REPO_TASK_WORDS,
    UNSCORED,
    DetailView,
    build_detail,
    build_rows,
    estimate_view,
)

log = structlog.get_logger()
router = APIRouter(prefix="/ui", tags=["ui"], include_in_schema=False)

_TEMPLATE_DIR = Path(__file__).parent / "templates"
#: How long one repo's open-issue list is reused. The picker filters this list
#: locally, so typing does not cost a GitHub call per keystroke.
ISSUE_CACHE_SECONDS = 60.0
#: The picker shows at most this many matches, and says so.
ISSUE_LIST_LIMIT = 100
MAX_FORM_BYTES = 16_384
#: Spans are sent in batches, so a trace is whole a few seconds after its task ends. Until this long after, the
#: Timeline asks again instead of calling it missing.
TRACE_SETTLE = timedelta(minutes=2)
#: The footer's "Source" and licence links. Here because the templates carry no literal URL.
SOURCE_URL = "https://github.com/repolace/repolace"

env = Environment(
    loader=FileSystemLoader(_TEMPLATE_DIR),
    autoescape=True,  # every template is HTML; there is no `|safe` on stored text anywhere
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
env.globals.update(
    # The website's origin, for the header and footer. A default so every page renders; `mount_ui` sets it from settings.
    site_url=UiSettings.model_fields["ui_site_url"].default,
    source_url=SOURCE_URL,
    statuses=[s.value for s in TaskStatus],
    status_labels=fmt.STATUS_LABELS,
    outcomes=[o.value for o in TaskOutcome],
    outcome_filters=OUTCOME_FILTERS,
    unscored=UNSCORED,
    poll=POLL,
    cap=TASK_COST_CAP_USD,
    stop_gloss=fmt.STOP_REASON_GLOSS,
    stop_reasons=AGENT_STOP_REASONS,
    money=fmt.money,
    money4=fmt.money4,
    duration=fmt.duration,
    relative=fmt.relative,
    absolute=fmt.absolute,
    short_id=fmt.short_id,
    is_https=fmt.is_https,
)



def render(name: str, status_code: int = 200, headers: dict[str, str] | None = None, **ctx: Any) -> HTMLResponse:
    html = env.get_template(name).render(now=datetime.now(UTC), **ctx)
    return HTMLResponse(html, status_code=status_code, headers=headers)


def error_page(status_code: int, message: str) -> HTMLResponse:
    return render("error.html", status_code=status_code, code=status_code, message=message)


def _parse_enum[E: Enum](value: str | None, enum: type[E], label: str) -> E | None:
    if value is None or value in ("", "all"):
        return None
    try:
        return enum(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"unknown {label}") from None


class Filters:
    """The list page's query string: parsed once, and rebuilt into links from here."""

    def __init__(self, status: str | None, outcome: str | None, benchmark: str | None):
        self.status = _parse_enum(status, TaskStatus, "status")
        self.unscored = outcome == UNSCORED
        self.outcome = None if self.unscored else _parse_enum(outcome, TaskOutcome, "outcome")
        self.benchmark = benchmark in ("1", "true", "on")

    @property
    def outcome_value(self) -> str:
        return UNSCORED if self.unscored else (self.outcome.value if self.outcome else "all")

    @property
    def active(self) -> bool:
        return self.status is not None or self.outcome_value != "all"

    def query(self, **overrides: str | None) -> str:
        params = {
            "status": self.status.value if self.status else None,
            "outcome": None if self.outcome_value == "all" else self.outcome_value,
            "benchmark": "1" if self.benchmark else None,
        }
        params.update(overrides)
        return urlencode({k: v for k, v in params.items() if v})


# --------------------------------------------------------------------------- pages


@router.get("/account", response_class=HTMLResponse)
async def account_page(
    checkout: str | None = None,
    user: User | None = Depends(optional_user),
    settings: BillingSettings = Depends(get_billing_settings),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Plan, usage and the billing buttons. Read-only: the forms post to `/billing/*` and `/auth/*`.

    `checkout` only selects a notice. It is never evidence of payment; the plan shown is the
    `subscriptions` row the verified webhook maintains.
    """
    ctx: dict[str, Any] = {
        "user": user,
        "signin_ready": settings.signin_ready,
        "stripe_ready": settings.stripe_ready,
        "notice": checkout if checkout in ("success", "cancelled") else None,
    }
    if user is not None and settings.signin_ready:
        sub = await db.scalar(select(Subscription).where(Subscription.user_id == user.id))
        plan = await plan_for_user(db, user.id)
        ctx |= {
            "plan": plan,
            "status": sub.status if sub else "no subscription",
            "period_end": sub.current_period_end if sub else None,
            "cancel_at": sub.cancel_at if sub else None,
            "has_subscription": sub is not None,
            # Checkout refuses these (409): the subscription still exists in Stripe.
            "unsettled": sub is not None and sub.status in UNSETTLED_STATUSES,
            "used": await tasks_started_this_month(db, user.id),
            "limit": allowance_for(plan),
        }
    return render("account.html", **ctx)


@router.get("/repos", response_class=HTMLResponse)
async def repos_page(db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)) -> HTMLResponse:
    rows = await visible_repos(db, viewer)
    rows = sorted(rows, key=lambda row: (row.full_name.casefold(), row.full_name))
    # "New task" only where the viewer can push: starting a task needs it (`require_push`).
    startable = {row.id for row in rows if viewer.can_push(row.github_repo_id)}
    return render(
        "repos.html",
        repos=[RepoOut.model_validate(r, from_attributes=True) for r in rows],
        startable=startable,
        last_tasks=await latest_tasks(db, [row.id for row in rows]),
        words=REPO_TASK_WORDS,
    )


async def latest_tasks(db: AsyncSession, repo_ids: list[UUID]) -> dict[UUID, Any]:
    """Each repository's newest product task as `(repo_id, issue_number, status)`; a repository with none is absent.

    It checks no access itself: `repo_ids` must already be the viewer's (`visible_repos`). Benchmark rows are
    left out, as in the task list's default.
    """
    if not repo_ids:
        return {}
    query = (
        select(Task.repo_id, Task.issue_number, Task.status)
        .where(Task.repo_id.in_(repo_ids), Task.eval_run_id.is_(None))
        .distinct(Task.repo_id)  # DISTINCT ON (repo_id): the first row of each group in the order below
        .order_by(Task.repo_id, Task.created_at.desc(), Task.id.desc())
    )
    return {row.repo_id: row for row in await db.execute(query)}


@router.get("/repos/{repo_id}/tasks", response_class=HTMLResponse)
async def tasks_page(
    repo_id: UUID,
    status: str | None = None,
    outcome: str | None = None,
    benchmark: str | None = None,
    db: AsyncSession = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> HTMLResponse:
    filters = Filters(status, outcome, benchmark)
    repo = await active_repo(db, repo_id, viewer)
    page = await _page(db, repo_id, filters, cursor=None, viewer=viewer)
    rows = await build_rows(db, page.items)
    return render(
        "tasks.html",
        repo=repo,
        can_start=viewer.can_push(repo.github_repo_id),
        rows=rows,
        next_cursor=page.next_cursor,
        filters=filters,
        running_count=sum(1 for r in rows if r.item.status is TaskStatus.RUNNING),
    )


@router.get("/repos/{repo_id}/tasks/more", response_class=HTMLResponse)
async def tasks_more(
    repo_id: UUID,
    cursor: str,
    status: str | None = None,
    outcome: str | None = None,
    benchmark: str | None = None,
    db: AsyncSession = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> HTMLResponse:
    filters = Filters(status, outcome, benchmark)
    repo = await active_repo(db, repo_id, viewer)
    page = await _page(db, repo_id, filters, cursor=cursor, viewer=viewer)
    return render(
        "_task_rows.html",
        repo=repo,
        rows=await build_rows(db, page.items),
        next_cursor=page.next_cursor,
        filters=filters,
        can_start=viewer.can_push(repo.github_repo_id),
    )


async def _page(db: AsyncSession, repo_id: UUID, filters: Filters, cursor: str | None, *, viewer: Viewer):
    return await query_task_page(
        db,
        repo_id,
        viewer=viewer,
        status=filters.status,
        outcome=filters.outcome,
        unscored=filters.unscored,
        cursor=cursor,
        include_benchmark=filters.benchmark,
    )


@router.get("/tasks/{task_id}/row", response_class=HTMLResponse)
async def task_row(task_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)) -> HTMLResponse:
    columns = [getattr(Task, name) for name in _LIST_COLUMNS]
    query = select(Task).options(load_only(*columns)).where(Task.id == task_id)
    if viewer.repo_ids is not None:
        # The access check `load_task_detail` makes, in the one query this fragment runs.
        query = query.join(RegisteredRepo, RegisteredRepo.id == Task.repo_id).where(
            RegisteredRepo.github_repo_id.in_(viewer.repo_ids)
        )
    task = (await db.execute(query)).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    (row,) = await build_rows(db, [list_item(task)])
    return render("_row_only.html", row=row)


async def _detail_view(db: AsyncSession, task_id: UUID, viewer: Viewer) -> DetailView:
    detail = await load_task_detail(db, task_id, viewer)
    if detail is None:
        raise HTTPException(status_code=404, detail="task not found")
    # Only after the access check above: both read rows of a task the viewer was just shown to may see.
    calls = await load_agent_calls(db, detail)
    now_passing = await load_now_passing(db, detail)
    # Diff parsing and highlighting is CPU work on agent-written text: off the event loop.
    return await run_in_threadpool(build_detail, detail, calls, now_passing)


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
async def task_page(
    request: Request, task_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)
) -> HTMLResponse:
    view = await _detail_view(db, task_id, viewer)
    return render("task.html", v=view, timeline=_has_timeline(request, view.detail))


@router.get("/tasks/{task_id}/live", response_class=HTMLResponse)
async def task_live(
    request: Request, task_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)
) -> HTMLResponse:
    """The polled part of the detail page. 286 tells htmx to stop polling once the task is terminal."""
    view = await _detail_view(db, task_id, viewer)
    timeline = _has_timeline(request, view.detail)
    return render("_task_live.html", status_code=200 if view.live else 286, v=view, timeline=timeline)


def _has_timeline(request: Request, detail: TaskDetail) -> bool:
    """A finished product task, on an install that reads traces. A running stage has no span yet."""
    return request.app.state.trace_reader is not None and detail.status not in LIVE_STATUSES and not detail.is_benchmark


@router.get("/tasks/{task_id}/timeline", response_class=HTMLResponse)
async def task_timeline(
    request: Request, task_id: UUID, db: AsyncSession = Depends(get_db), viewer: Viewer = Depends(require_viewer)
) -> HTMLResponse:
    """The Timeline section, read from Tempo. A failure there is a sentence in the section, never an error page."""
    detail = await load_task_detail(db, task_id, viewer)  # the access check
    if detail is None or not _has_timeline(request, detail):
        raise HTTPException(status_code=404, detail="task not found")
    trace_id = await load_trace_id(db, detail)
    await db.rollback()  # give the connection back before waiting on another service
    reader: TraceReader = request.app.state.trace_reader
    try:
        timeline = await reader.timeline(trace_id, task_id) if trace_id else None
    except TraceUnavailable:
        return render("_timeline.html", state="unavailable", task_id=task_id)
    settling = detail.completed_at is not None and datetime.now(UTC) - detail.completed_at < TRACE_SETTLE
    if trace_id and settling and (timeline is None or not timeline.complete):
        return render("_timeline.html", state="pending", task_id=task_id)
    if timeline is None:
        return render("_timeline.html", state="missing", task_id=task_id)
    return render("_timeline.html", state="ready", task_id=task_id, view=build_timeline(timeline))


# --------------------------------------------------------------------------- new task


async def _cached_issues(
    request: Request, db: AsyncSession, github: GithubClient, repo_id: UUID, *, viewer: Viewer
) -> list[IssueOut]:
    """Open issues, cached per repository for a minute. The access check runs before the cache is read,
    because the cache is shared by every viewer."""
    await active_repo(db, repo_id, viewer)
    cache: dict[UUID, tuple[float, list[IssueOut]]] = getattr(request.app.state, "ui_issue_cache", None) or {}
    request.app.state.ui_issue_cache = cache
    hit = cache.get(repo_id)
    if hit is not None and time.monotonic() - hit[0] < ISSUE_CACHE_SECONDS:
        return hit[1]
    issues = await fetch_issues(db, github, repo_id, viewer)
    cache[repo_id] = (time.monotonic(), issues)
    return issues


def _filter_issues(issues: list[IssueOut], q: str) -> list[IssueOut]:
    needle = q.strip().lower().lstrip("#")
    if not needle:
        return issues
    return [i for i in issues if needle in i.title.lower() or needle in str(i.number) or any(needle in lb.lower() for lb in i.labels)]


async def _new_task_context(
    request: Request,
    db: AsyncSession,
    github: GithubClient,
    repo_id: UUID,
    *,
    viewer: Viewer,
    issue_number: int | None,
    target_branch: str | None,
    form_error: str | None = None,
    branch_error: str | None = None,
) -> dict[str, Any]:
    repo = await active_repo(db, repo_id, viewer)
    require_push(viewer, repo)  # the new-task page is only for people who may start one
    problems: list[str] = []
    issues: list[IssueOut] = []
    branches = []
    try:
        issues = await _cached_issues(request, db, github, repo_id, viewer=viewer)
    except HTTPException as exc:
        problems.append(f"Could not load open issues: {exc.detail}")
    try:
        branches = await fetch_branches(db, github, repo_id, viewer)
    except HTTPException as exc:
        problems.append(f"Could not load branches: {exc.detail}")
    estimate = estimate_view(await compute_estimate(db, repo_id, viewer))
    names = [b.name for b in branches]
    chosen = target_branch or repo.default_branch
    if chosen not in names and names:
        # An unknown posted branch is shown as posted (so the error can name it); the
        # select still lists the real ones.
        names = [chosen, *names] if target_branch else names
    picked = next((i for i in issues if i.number == issue_number), None)
    return {
        "repo": repo,
        "issues": issues[:ISSUE_LIST_LIMIT],
        "issue_total": len(issues),
        "branches": branches,
        "branch_names": names,
        "default_branch": repo.default_branch,
        "chosen_branch": chosen,
        "picked": picked,
        "issue_number": issue_number,
        "estimate": estimate,
        "problems": problems,
        "form_error": form_error,
        "branch_error": branch_error,
        "q": "",
        "oob": False,
    }


@router.get("/repos/{repo_id}/tasks/new", response_class=HTMLResponse)
async def new_task_page(
    request: Request,
    repo_id: UUID,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    viewer: Viewer = Depends(require_viewer),
) -> HTMLResponse:
    ctx = await _new_task_context(request, db, github, repo_id, viewer=viewer, issue_number=None, target_branch=None)
    return render("new_task.html", **ctx)


@router.get("/repos/{repo_id}/tasks/new/issues", response_class=HTMLResponse)
async def new_task_issues(
    request: Request,
    repo_id: UUID,
    q: str = "",
    issue_number: str | None = None,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    viewer: Viewer = Depends(require_viewer),
) -> HTMLResponse:
    issues = await _cached_issues(request, db, github, repo_id, viewer=viewer)
    matches = _filter_issues(issues, q)
    return render(
        "_issues.html",
        issues=matches[:ISSUE_LIST_LIMIT],
        issue_total=len(matches),
        issue_number=_int_or_none(issue_number),
        q=q,
        oob=True,
    )


@router.get("/repos/{repo_id}/tasks/new/confirm", response_class=HTMLResponse)
async def new_task_confirm(
    request: Request,
    repo_id: UUID,
    issue_number: str | None = None,
    target_branch: str | None = None,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    viewer: Viewer = Depends(require_viewer),
) -> HTMLResponse:
    repo = await active_repo(db, repo_id, viewer)
    number = _int_or_none(issue_number)
    issues = await _cached_issues(request, db, github, repo_id, viewer=viewer) if number is not None else []
    picked = next((i for i in issues if i.number == number), None)
    estimate = estimate_view(await compute_estimate(db, repo_id, viewer))
    return render(
        "_confirm.html",
        repo=repo,
        picked=picked,
        issue_number=number,
        chosen_branch=(target_branch or repo.default_branch),
        estimate=estimate,
    )


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


@router.post("/repos/{repo_id}/tasks")
async def create_task_form(
    request: Request,
    repo_id: UUID,
    db: AsyncSession = Depends(get_db),
    github: GithubClient = Depends(get_github_client),
    publisher: TaskPublisher = Depends(get_publisher),
    owner_id: UUID | None = Depends(enqueue_owner),
    viewer: Viewer = Depends(require_viewer),
    spend_cap: Decimal | None = Depends(daily_spend_cap),
):
    """Enqueue through the same function as `POST /repos/{id}/tasks`, then redirect to the task."""
    if not same_origin(request):
        log.warning("ui.enqueue.cross_origin", origin=request.headers.get("origin"), host=request.headers.get("host"))
        return error_page(403, "Cross-origin request refused. Submit the form from this site.")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        return error_page(400, "Bad Content-Length.")
    if declared > MAX_FORM_BYTES:
        return error_page(413, "Form too large.")
    buffer = bytearray()
    async for chunk in request.stream():  # a chunked body has no Content-Length, so cap what arrives too
        buffer += chunk
        if len(buffer) > MAX_FORM_BYTES:
            return error_page(413, "Form too large.")
    raw = bytes(buffer)
    form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True).items()}
    number = _int_or_none(form.get("issue_number"))
    branch = (form.get("target_branch") or "").strip() or None

    async def again(message: str, status_code: int, is_branch: bool = False) -> HTMLResponse:
        ctx = await _new_task_context(
            request, db, github, repo_id, viewer=viewer, issue_number=number, target_branch=branch,
            form_error=message, branch_error=message if is_branch else None,
        )
        return render("new_task.html", status_code=status_code, **ctx)

    if number is None or number <= 0:
        return await again("Pick an issue first.", 422)
    try:
        body = CreateTaskRequest(issue_number=number, target_branch=branch)
    except ValidationError:
        return await again("That issue number is not valid.", 422)
    await active_repo(db, repo_id, viewer)  # 404 for an unknown or hidden repo, not a form error
    try:
        created = await enqueue_task(
            db, github, repo_id, body, publisher, owner_id, viewer=viewer, spend_cap=spend_cap
        )
    except HTTPException as exc:
        return await again(str(exc.detail), exc.status_code, is_branch=exc.status_code in (400, 422))
    return RedirectResponse(f"/ui/tasks/{created.id}", status_code=303)


def redirect_root() -> RedirectResponse:
    return RedirectResponse("/ui/repos", status_code=307)
