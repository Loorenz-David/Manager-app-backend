"""EXECUTION_TASK_RETENTION: finished execution tasks and their payloads are deleted once
old; live tasks and recent history are kept. Assertions name this test's own rows only:
the table is shared by every test in the database."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from beyo_manager.domain.execution.enums import EventTaskOriginSourceEnum, ExecutionTaskStateEnum, TaskType
from beyo_manager.domain.schedulers.enums import RecurringSchedulerTypeEnum, SchedulerStateEnum
from beyo_manager.models.tables.execution.execution_payload import ExecutionPayload
from beyo_manager.models.tables.execution.execution_task import ExecutionTask
from beyo_manager.models.tables.schedulers.recurring_scheduler import RecurringScheduler
from beyo_manager.services.infra.execution.task_factory import create_execution_task
from beyo_manager.services.infra.schedulers.recurring_scheduler_runner import RECURRING_TYPE_TO_TASK_TYPE
from beyo_manager.services.tasks.execution import prune_finished_execution_tasks as module
from beyo_manager.services.tasks.execution.prune_finished_execution_tasks import prune_finished_execution_tasks
from beyo_manager.workers.tasks_worker import HANDLER_MAP

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

NOW = datetime.now(timezone.utc)
S = ExecutionTaskStateEnum


async def _task(db_session, state, *, created_days_ago, completed_days_ago=None) -> str:
    task = await create_execution_task(
        db_session, TaskType.NOTIFICATION, {"t": "retention"}, EventTaskOriginSourceEnum.INSTANT,
    )
    task.state = state
    task.created_at = NOW - timedelta(days=created_days_ago)
    task.completed_at = None if completed_days_ago is None else NOW - timedelta(days=completed_days_ago)
    await db_session.flush()
    return task.client_id


async def _surviving(db_session, ids) -> set[str]:
    return set(
        (await db_session.execute(select(ExecutionTask.client_id).where(ExecutionTask.client_id.in_(ids)))).scalars()
    )


async def _payloads_of(db_session, ids) -> set[str]:
    return set(
        (
            await db_session.execute(
                select(ExecutionPayload.execution_task_id).where(ExecutionPayload.execution_task_id.in_(ids))
            )
        ).scalars()
    )


async def test_finished_tasks_go_after_30_days_failed_after_90_and_live_ones_never(db_session):
    rows = {
        "completed-31d": await _task(db_session, S.COMPLETED, created_days_ago=31, completed_days_ago=31),
        "cancel-31d": await _task(db_session, S.CANCEL, created_days_ago=31, completed_days_ago=31),
        "fail-91d": await _task(db_session, S.FAIL, created_days_ago=91),
        # kept
        "completed-29d": await _task(db_session, S.COMPLETED, created_days_ago=29, completed_days_ago=29),
        "completed-late": await _task(db_session, S.COMPLETED, created_days_ago=60, completed_days_ago=1),
        "fail-89d": await _task(db_session, S.FAIL, created_days_ago=89),
        "fail-31d": await _task(db_session, S.FAIL, created_days_ago=31, completed_days_ago=31),
        **{
            f"{state.value}-400d": await _task(db_session, state, created_days_ago=400)
            for state in (S.OPEN, S.PENDING, S.IN_PROGRESS, S.RETRYING, S.RETRY_SCHEDULED)
        },
    }
    expired = {rows["completed-31d"], rows["cancel-31d"], rows["fail-91d"]}

    await prune_finished_execution_tasks(db_session, now=NOW)

    ids = list(rows.values())
    assert await _surviving(db_session, ids) == set(ids) - expired
    assert await _payloads_of(db_session, ids) == set(ids) - expired


async def test_deletes_in_batches_until_nothing_expired_is_left(db_session):
    ids = [await _task(db_session, S.COMPLETED, created_days_ago=40, completed_days_ago=40) for _ in range(5)]

    deleted = await prune_finished_execution_tasks(db_session, now=NOW, batch_size=2)

    assert deleted >= 5
    assert await _surviving(db_session, ids) == set()


async def test_retention_is_scheduled_daily_and_handled(db_session):
    scheduler = await db_session.scalar(
        select(RecurringScheduler).where(RecurringScheduler.type == RecurringSchedulerTypeEnum.EXECUTION_TASK_RETENTION)
    )
    assert scheduler is not None, "the migration seeds the recurring scheduler row"
    assert (scheduler.state, scheduler.interval, scheduler.interval_value.value) == (SchedulerStateEnum.ACTIVE, 1, "days")
    assert scheduler.created_at.hour == 3
    task_type = RECURRING_TYPE_TO_TASK_TYPE[RecurringSchedulerTypeEnum.EXECUTION_TASK_RETENTION]
    assert task_type == TaskType.EXECUTION_TASK_RETENTION
    assert HANDLER_MAP[task_type] is module.handle_execution_task_retention
