"""The global daily spending cap, checked when a task is enqueued (`DAILY_SPEND_CAP_USD`).

The per-task budget bounds one task; this bounds a day. It is one number for the whole install, not
per user, and applies to every enqueue through the API and the UI, signed in or not. The benchmark
runner inserts its own rows and is not affected.

What counts against the cap:

- spent: `llm_calls.cost_usd` of product tasks (`eval_run_id IS NULL`) over the last 24 hours, a
  rolling window, so there is no midnight at which a second full day's budget opens;
- reserved: for each queued or running product task, what is left of its per-task cap
  (`TASK_COST_CAP_USD` less what it has already recorded, never below 0). Without it a burst of
  enqueues would all pass while nothing had been spent yet;
- the new task's own `TASK_COST_CAP_USD`.

So a task is accepted only if the total stays within the cap even when it and every unfinished task
use their whole budget. A cap below `TASK_COST_CAP_USD` therefore refuses every task.

It limits what is enqueued; it does not stop a running task. It can be exceeded by a call that
overshoots its task's budget, and by a worker that raises `REPOLACE_TASK_MAX_USD`, which this
process never sees. A call with no recorded price counts as 0.
"""

from datetime import timedelta
from decimal import Decimal

import structlog
from fastapi import Depends, HTTPException
from repolace_shared.db.models import LLMCall, Task, TaskStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from repolace_api.config import BillingSettings, get_billing_settings

log = structlog.get_logger()

#: Mirrors `repolace_gateway.budget.DEFAULT_MAX_USD` (the default per-task cap; a run that sets
#: `REPOLACE_TASK_MAX_USD` is not reflected here, because the API process never sees it). Not
#: imported: the gateway package pulls LiteLLM, which the API image must not
#: carry (see the dependency direction in CLAUDE.md, "Architecture"; the cap is described in
#: .claude/rules/api-and-ui.md). Change both together. The conflict resolver's own budget is taken
#: from what the agent left (`repolace_pipeline.conflicts.resolver_budget`), so it fits inside this.
TASK_COST_CAP_USD = Decimal("2.00")

SPEND_WINDOW = timedelta(hours=24)
RETRY_AFTER_SECONDS = 3600
#: One lock for the whole install: the cap is global, so every enqueue must see the others' rows.
_LOCK_KEY = "tasks-daily-spend-cap"
REFUSAL = (
    "the daily spending limit for this service has been reached, so no new task can be started right now. "
    "It counts the last 24 hours and the tasks still queued or running; try again later"
)


def daily_spend_cap(settings: BillingSettings = Depends(get_billing_settings)) -> Decimal | None:
    """The cap in dollars, or None when it is turned off (empty or 0)."""
    return settings.daily_spend_cap_usd or None


async def committed_spend(db: AsyncSession) -> tuple[Decimal, Decimal]:
    """`(spent, reserved)` in dollars, as the module docstring defines them.

    One statement, so both are read from one snapshot: with two, a task that finished in between
    would drop out of the reservation without its last calls being in the sum.
    """
    spent = (
        select(func.coalesce(func.sum(LLMCall.cost_usd), 0))
        .join(Task, Task.id == LLMCall.task_id)
        .where(Task.eval_run_id.is_(None), LLMCall.created_at >= func.now() - SPEND_WINDOW)
        .scalar_subquery()
    )
    # Per unfinished task, over all its calls (not only the window's): what its budget has left.
    unfinished = (
        select(func.greatest(TASK_COST_CAP_USD - func.coalesce(func.sum(LLMCall.cost_usd), 0), 0).label("remaining"))
        .select_from(Task)
        .outerjoin(LLMCall, LLMCall.task_id == Task.id)
        .where(Task.status.in_((TaskStatus.QUEUED, TaskStatus.RUNNING)), Task.eval_run_id.is_(None))
        .group_by(Task.id)
        .subquery()
    )
    reserved = select(func.coalesce(func.sum(unfinished.c.remaining), 0)).scalar_subquery()
    row = (await db.execute(select(spent, reserved))).one()
    return Decimal(row[0]), Decimal(row[1])


async def enforce_daily_spend_cap(db: AsyncSession, cap: Decimal | None) -> None:
    """Raise 503 when one more task could take the total over `cap`. None means no cap.

    Same locking as `billing_limits.enforce_allowance`: a transaction-scoped advisory lock, released
    by the commit that follows the insert, so two concurrent enqueues cannot both read the same total.
    Call it after the allowance check (so the two locks are always taken in one order) and
    immediately before the insert.

    On refusal it commits (nothing has been written) to release the lock before raising: the UI
    answers by calling GitHub to redraw the form, and every other enqueue would wait behind that.
    """
    if cap is None:
        return
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(_LOCK_KEY, 0))))
    spent, reserved = await committed_spend(db)
    if spent + reserved + TASK_COST_CAP_USD <= cap:
        return
    await db.commit()
    # The figures go to the log only: they describe every user's tasks.
    log.warning("spend_cap.refused", cap_usd=str(cap), spent_usd=str(spent), reserved_usd=str(reserved))
    raise HTTPException(status_code=503, detail=REFUSAL, headers={"Retry-After": str(RETRY_AFTER_SECONDS)})
