"""The beat jobs: republish lost `queued` rows, fail abandoned `running` ones, measure the queue.

They run on their own queue (`WorkerSettings.maintenance_queue`) in a worker of their own, so a
prefork pool whose every child is busy on a long task cannot starve them. Each opens a short-lived
engine in its own event loop; none needs the pipeline.
"""

import asyncio
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Any, Protocol

import structlog
from repolace_shared import telemetry
from repolace_shared.config import SharedSettings
from repolace_shared.db.models import Task, TaskStatus
from repolace_shared.db.session import create_engine, create_session_factory
from repolace_shared.tasks_recovery import (
    fail_if_heartbeat_stale,
    remove_task_containers,
    running_with_stale_heartbeat,
)
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repolace_worker.celery_app import QUEUE_STATS_TASK_NAME, REAP_TASK_NAME, RUN_TASK_NAME, SWEEP_TASK_NAME, celery_app
from repolace_worker.config import get_worker_settings

log = structlog.get_logger()

SessionFactory = async_sessionmaker[AsyncSession]
Publish = Callable[[uuid.UUID], Any]

ABANDONED_MESSAGE = "runner: abandoned"


class SweepClaims(Protocol):
    """The per-task "already republished" marker, so a backlog is republished once per window."""

    def claim(self, task_id: uuid.UUID) -> bool: ...

    def release(self, task_id: uuid.UUID) -> None: ...


class RedisSweepClaims:
    """`SET repolace:swept:<task id> 1 NX EX <seconds>`: one republish per task per window."""

    def __init__(self, redis_url: str, ttl_seconds: int) -> None:
        import redis

        self._redis = redis.Redis.from_url(redis_url, socket_connect_timeout=3, socket_timeout=3)
        self._ttl = ttl_seconds

    def claim(self, task_id: uuid.UUID) -> bool:
        return bool(self._redis.set(f"repolace:swept:{task_id}", 1, nx=True, ex=self._ttl))

    def release(self, task_id: uuid.UUID) -> None:
        self._redis.delete(f"repolace:swept:{task_id}")

    def close(self) -> None:
        self._redis.close()


def publish_by_name(task_id: uuid.UUID, *, expires: float | None = None) -> None:
    """`send_task` by name with the row id as the Celery id, as the API does. No broker retry.

    `expires` (seconds) makes a message that nobody consumed in time dead on arrival at a worker,
    which is what keeps a backlog from holding several live copies of one row.
    """
    options = {} if expires is None else {"expires": expires}
    celery_app.send_task(RUN_TASK_NAME, args=[str(task_id)], task_id=str(task_id), retry=False, **options)


async def sweep_queued(
    factory: SessionFactory,
    min_age: timedelta,
    publish: Publish = publish_by_name,
    *,
    claims: SweepClaims,
    max_per_tick: int = 50,
    scan_limit: int | None = None,
) -> list[uuid.UUID]:
    """Republish `queued` non-benchmark rows older than `min_age`, at most once per dedupe window.

    A row is republished only if its Redis key could be set, so the next tick (and the next after
    that) leaves it alone until the key expires; at most `max_per_tick` are sent per call. The first
    connection error (broker or Redis) **aborts the tick** and is logged once: retrying each row
    against a dead broker is what turns an outage into a storm. A duplicate message that does get
    through is harmless: same task id, and the claim is conditional. Benchmark rows (`eval_run_id`
    set) belong to the eval runner and are never published.

    The query reads at most `scan_limit` rows, oldest first (default `WorkerSettings.sweeper_scan_limit`),
    so a long backlog costs a bounded read each tick instead of every old id in the table.
    """
    if scan_limit is None:
        scan_limit = get_worker_settings().sweeper_scan_limit
    async with factory() as session:
        rows = await session.scalars(
            select(Task.id)
            .where(
                Task.status == TaskStatus.QUEUED,
                Task.eval_run_id.is_(None),
                Task.created_at < func.now() - min_age,
            )
            .order_by(Task.created_at, Task.id)
            .limit(scan_limit)
        )
        ids = list(rows)
    published: list[uuid.UUID] = []
    for task_id in ids:
        if len(published) >= max_per_tick:
            break
        try:
            if not claims.claim(task_id):
                continue
        except Exception:
            log.exception("worker.sweeper.dedupe_unavailable", aborted=True)
            break
        try:
            publish(task_id)
        except Exception:
            # Free the key so the next tick may try again, then stop: the broker is not answering.
            with suppress(Exception):
                claims.release(task_id)
            log.exception("worker.sweeper.publish_failed", task_id=str(task_id), aborted=True)
            break
        published.append(task_id)
    if published:
        log.info("worker.sweeper.republished", count=len(published))
    return published


async def reap_abandoned(
    factory: SessionFactory,
    stale_after: timedelta,
    remove_containers: Callable[[uuid.UUID], Any] = remove_task_containers,
    *,
    long_stale_factor: float = 3.0,
) -> list[uuid.UUID]:
    """Fail `running` rows with a stale heartbeat (`runner: abandoned`) and remove their containers.

    The staleness test is re-evaluated **inside the UPDATE** (`fail_if_heartbeat_stale`), so a
    heartbeat that lands between the SELECT and the write leaves the row running, and containers are
    removed only for rows that UPDATE actually failed. Reaches only containers on this process's own
    docker host.

    Product rows only (`eval_run_id IS NULL`), like the sweeper: a benchmark row belongs to the eval
    runner, which settles them itself when the operator runs `run --mark-abandoned`. A reaper that
    failed one would also remove the sandbox containers of a host process it knows nothing about.
    """
    long_stale = await running_with_stale_heartbeat(factory, stale_after * long_stale_factor, product_only=True)
    if long_stale:
        log.warning(
            "worker.reaper.long_stale",
            count=len(long_stale),
            hint="rows stale for several thresholds: the maintenance worker was probably down",
        )
    reaped: list[uuid.UUID] = []
    for stale in await running_with_stale_heartbeat(factory, stale_after, product_only=True):
        if await fail_if_heartbeat_stale(factory, stale.task_id, ABANDONED_MESSAGE, stale_after):
            reaped.append(stale.task_id)
            log.error("worker.reaper.abandoned", task_id=str(stale.task_id))
            try:
                await remove_containers(stale.task_id)
            except Exception:
                log.exception("worker.reaper.container_cleanup_failed", task_id=str(stale.task_id))
    return reaped


async def queue_stats(factory: SessionFactory, stale_after: timedelta) -> dict[str, float]:
    """The product queue, from the rows and not the broker: a lost message is a queued row all the same.

    Benchmark rows are left out, as everywhere in this module: a sweep queues dozens for hours by design.
    """
    queued, running = Task.status == TaskStatus.QUEUED, Task.status == TaskStatus.RUNNING
    stale = running & (func.coalesce(Task.heartbeat_at, Task.started_at, Task.created_at) < func.now() - stale_after)
    async with factory() as session:
        row = (
            await session.execute(
                select(
                    func.count().filter(queued),
                    func.count().filter(running),
                    func.count().filter(stale),
                    func.extract("epoch", func.now() - func.min(case((queued, Task.created_at)))),
                ).where(Task.status.in_((TaskStatus.QUEUED, TaskStatus.RUNNING)), Task.eval_run_id.is_(None))
            )
        ).one()
    return {
        "tasks.queued": float(row[0]),
        "tasks.running": float(row[1]),
        "tasks.stale": float(row[2]),
        # 0 for an empty queue, not absent: absent means this job is not running.
        "tasks.oldest_queued_seconds": float(row[3] or 0),
    }


async def _with_factory(job: Callable[[SessionFactory], Any]) -> Any:
    engine = create_engine(SharedSettings().database_url)
    try:
        return await job(create_session_factory(engine))
    finally:
        await engine.dispose()


@celery_app.task(name=SWEEP_TASK_NAME)
def sweep_queued_job() -> int:
    settings = get_worker_settings()
    age = timedelta(seconds=settings.sweeper_min_age_seconds)
    claims = RedisSweepClaims(SharedSettings().redis_url, settings.sweeper_dedupe_seconds)
    try:
        return len(
            asyncio.run(
                _with_factory(
                    lambda factory: sweep_queued(
                        factory,
                        age,
                        # One dedupe window is the longest a row is left alone, so a copy still
                        # unconsumed after it is dead before the next one is published.
                        partial(publish_by_name, expires=settings.sweeper_dedupe_seconds),
                        claims=claims,
                        max_per_tick=settings.sweeper_max_per_tick,
                        scan_limit=settings.sweeper_scan_limit,
                    )
                )
            )
        )
    finally:
        claims.close()


@celery_app.task(name=REAP_TASK_NAME)
def reap_abandoned_job() -> int:
    settings = get_worker_settings()
    stale = timedelta(seconds=settings.reaper_stale_seconds)
    factor = settings.reaper_long_stale_factor
    return len(asyncio.run(_with_factory(lambda factory: reap_abandoned(factory, stale, long_stale_factor=factor))))


@celery_app.task(name=QUEUE_STATS_TASK_NAME)
def queue_stats_job() -> None:
    if not telemetry.gauges_enabled():
        return
    stale = timedelta(seconds=get_worker_settings().reaper_stale_seconds)
    telemetry.record_gauges(asyncio.run(_with_factory(lambda factory: queue_stats(factory, stale))))
