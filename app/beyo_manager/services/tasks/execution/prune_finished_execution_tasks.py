"""EXECUTION_TASK_RETENTION: delete finished execution tasks (and their payloads) once old.

Nothing pruned `execution_tasks` / `execution_payloads` before this job: every background
job's every run stayed forever (~86k rows by 2026-12, 99.8% completed). This runs daily on
the recurring scheduler.

What is deleted, measured from when a task finished (`completed_at`; a failed task never
gets one, so its `created_at`):

- `completed` and `cancel` after `FINISHED_RETENTION` (30 days). Nothing reads them: the
  router, the workers and the e-mail watcher read only live states, and the stock-report
  consistency check reads `delayed_schedulers`, not tasks.
- `fail` after `FAILED_RETENTION` (90 days). They are the debugging evidence, and the
  Connecteam dead-letter tool (`operations/connecteam_dead_letter.py`) replays them, so a
  failed Connecteam event older than that can no longer be replayed.

Live states (open, pending, in progress, retrying, retry scheduled) are never touched.
Deleted in batches, payload before task (foreign key), each batch its own transaction, so
the first run on a large table holds no long lock.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.execution.enums import ExecutionTaskStateEnum
from beyo_manager.models.database import get_db_session
from beyo_manager.models.tables.execution.execution_payload import ExecutionPayload
from beyo_manager.models.tables.execution.execution_task import ExecutionTask
from beyo_manager.services.commands.utils.transaction import maybe_begin

logger = logging.getLogger(__name__)

FINISHED_RETENTION = timedelta(days=30)
FAILED_RETENTION = timedelta(days=90)
BATCH_SIZE = 2000

_FINISHED_STATES = (ExecutionTaskStateEnum.COMPLETED, ExecutionTaskStateEnum.CANCEL)


async def handle_execution_task_retention(raw: dict, task_id: str) -> None:
    del raw
    async for session in get_db_session():
        deleted = await prune_finished_execution_tasks(session)
        logger.info("execution_task_retention.completed | task_id=%s deleted=%d", task_id, deleted)


async def prune_finished_execution_tasks(
    session: AsyncSession, *, now: datetime | None = None, batch_size: int = BATCH_SIZE
) -> int:
    """Delete every expired finished task and its payload. Returns how many tasks."""
    now = now or datetime.now(timezone.utc)
    finished_at = func.coalesce(ExecutionTask.completed_at, ExecutionTask.created_at)
    expired = or_(
        ExecutionTask.state.in_(_FINISHED_STATES) & (finished_at < now - FINISHED_RETENTION),
        (ExecutionTask.state == ExecutionTaskStateEnum.FAIL) & (finished_at < now - FAILED_RETENTION),
    )
    total = 0
    while True:
        async with maybe_begin(session):
            ids = (
                await session.execute(
                    select(ExecutionTask.client_id)
                    .where(expired)
                    .order_by(ExecutionTask.created_at)
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            if ids:
                await session.execute(delete(ExecutionPayload).where(ExecutionPayload.execution_task_id.in_(ids)))
                await session.execute(delete(ExecutionTask).where(ExecutionTask.client_id.in_(ids)))
        total += len(ids)
        if len(ids) < batch_size:
            return total
