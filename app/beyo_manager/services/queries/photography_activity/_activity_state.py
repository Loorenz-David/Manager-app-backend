"""The photographer's activity pointer: reading it, checking it against Manager, rendering it.

Contract v2 §6.2 (`ActivityState`) and §6.7. The pointer
(`photography_worker_activities`) only names what the integration is recording; whether
Manager is *actually* still recording it is read from the existing step and declared-state
records every time (`is_still_recording`), because a manager, a clock-out or a task
deletion can stop it without the integration hearing about it.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord

KIND_PHOTOGRAPHY_TASK = "photography_task"
KIND_NON_TASK = "non_task"

ENDED_CONNECTION_LOST = "connection_lost"
ENDED_CHANGED_IN_MANAGER = "changed_in_manager"
ENDED_COMPLETED = "completed"

# D7: a 60 s heartbeat, and the sweeper stops the time after 3 minutes of silence.
HEARTBEAT_EXPIRY = timedelta(minutes=3)


async def load_activity_row(
    session: AsyncSession, workspace_id: str, worker_id: str
) -> PhotographyWorkerActivity | None:
    return await session.scalar(
        select(PhotographyWorkerActivity).where(
            PhotographyWorkerActivity.workspace_id == workspace_id,
            PhotographyWorkerActivity.worker_id == worker_id,
        )
    )


async def is_still_recording(session: AsyncSession, row: PhotographyWorkerActivity) -> bool:
    """True when Manager still records exactly what the pointer names.

    `photography_task`: the step is live, on a live task, WORKING, and its open record is
    credited to this worker. Anything else means Manager stopped it (a manager paused or
    completed it, the photographer clocked out, the task was deleted) or someone else is
    now working it.
    """
    if row.kind is None:
        return False
    if row.kind == KIND_PHOTOGRAPHY_TASK:
        if row.step_id is None:
            return False
        credited = await session.scalar(
            select(func.coalesce(StepStateRecord.credited_user_id, StepStateRecord.created_by_id))
            .join(TaskStep, TaskStep.client_id == StepStateRecord.step_id)
            .join(Task, Task.client_id == TaskStep.task_id)
            .where(
                StepStateRecord.workspace_id == row.workspace_id,
                StepStateRecord.step_id == row.step_id,
                StepStateRecord.exited_at.is_(None),
                StepStateRecord.is_deleted.is_(False),
                StepStateRecord.state == TaskStepStateEnum.WORKING,
                TaskStep.state == TaskStepStateEnum.WORKING,
                TaskStep.is_deleted.is_(False),
                Task.is_deleted.is_(False),
            )
            .limit(1)
        )
        return credited == row.worker_id
    # `non_task`: the declaration it opened is still open (a clock-out, a Manager-side
    # declaration or close, or a step started in Manager closes it).
    if row.declared_record_id is None:
        return False
    open_id = await session.scalar(
        select(UserDeclaredStateRecord.client_id).where(
            UserDeclaredStateRecord.workspace_id == row.workspace_id,
            UserDeclaredStateRecord.client_id == row.declared_record_id,
            UserDeclaredStateRecord.user_id == row.worker_id,
            UserDeclaredStateRecord.exited_at.is_(None),
        )
    )
    return open_id is not None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def serialize_activity_state(
    worker_id: str,
    row: PhotographyWorkerActivity | None,
    *,
    item: Item | None,
    recording: bool,
    observed_at: datetime,
) -> dict:
    """`ActivityState` (contract §6.2). `recording=False` on a pointer that still names an
    activity means Manager stopped it without the integration: it renders as ended,
    `changed_in_manager`, noticed at `observed_at`."""
    if row is None:
        return {
            "workerId": worker_id,
            "ownerInstanceId": None,
            "lastSequence": None,
            "current": None,
            "lastHeartbeatAt": None,
            "heartbeatExpiresAt": None,
            "ended": None,
        }
    current = None
    ended = None
    if row.kind is not None and recording:
        current = {
            "kind": row.kind,
            "itemId": row.item_id,
            "item": {"sku": item.sku, "articleNumber": item.article_number} if item is not None else None,
            "photographyRef": row.step_id if row.kind == KIND_PHOTOGRAPHY_TASK else None,
            "pauseReasonId": row.pause_reason_id if row.kind == KIND_NON_TASK else None,
            "since": _iso(row.activated_at),
            "sessionRef": row.session_ref,
        }
    elif row.kind is not None:
        ended = {"reason": ENDED_CHANGED_IN_MANAGER, "at": _iso(observed_at)}
    elif row.ended_reason is not None:
        ended = {"reason": row.ended_reason, "at": _iso(row.ended_at)}
    return {
        "workerId": worker_id,
        "ownerInstanceId": row.owner_instance_id,
        "lastSequence": row.last_sequence,
        "current": current,
        "lastHeartbeatAt": _iso(row.last_heartbeat_at),
        "heartbeatExpiresAt": (
            _iso(row.last_heartbeat_at + HEARTBEAT_EXPIRY)
            if current is not None and row.last_heartbeat_at is not None
            else None
        ),
        "ended": ended,
    }
