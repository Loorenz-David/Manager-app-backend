"""Which Photography step a `complete` / `mark-time-inaccurate` call is about (contract §7, §7a).

Shared by both commands so they agree on what `photographyRef` may name and which step
Manager picks without one.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskItemRoleEnum
from beyo_manager.domain.transitions.enums import TransitionReasonEnum
from beyo_manager.errors.validation import ConflictError
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.services.commands.task_steps.assign_worker_to_step import (
    assign_worker_to_step_in_session,
)
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.items.resolve_item_ref import (
    latest_primary_task,
    open_photography_step,
    photography_target_task,
)

NOT_OPEN_STEP_STATES = (
    TaskStepStateEnum.SKIPPED,
    TaskStepStateEnum.CANCELLED,
    TaskStepStateEnum.FAILED,
    TaskStepStateEnum.BLOCKED,
)


def no_photography_task() -> ConflictError:
    return ConflictError("NO_PHOTOGRAPHY_TASK: the item has no Photography step to act on.")


async def step_named_by_ref(
    session: AsyncSession, workspace_id: str, item_id: str, photography_section_id: str, photography_ref: str
) -> TaskStep:
    """The step `photographyRef` names. It must be a live Photography step on a live task
    that holds this item as its active PRIMARY item; otherwise 409 `PHOTOGRAPHY_REF_MISMATCH`."""
    step = await session.scalar(
        select(TaskStep)
        .join(
            TaskItem,
            (TaskItem.task_id == TaskStep.task_id)
            & (TaskItem.workspace_id == TaskStep.workspace_id)
            & (TaskItem.item_id == item_id)
            & (TaskItem.role == TaskItemRoleEnum.PRIMARY)
            & TaskItem.removed_at.is_(None),
        )
        .join(Task, (Task.client_id == TaskStep.task_id) & Task.is_deleted.is_(False))
        .where(
            TaskStep.workspace_id == workspace_id,
            TaskStep.client_id == photography_ref,
            TaskStep.working_section_id == photography_section_id,
            TaskStep.is_deleted.is_(False),
        )
    )
    if step is None:
        raise ConflictError(
            f"PHOTOGRAPHY_REF_MISMATCH: {photography_ref} is not a Photography step of this item."
        )
    return step


async def open_step_for_item(
    session: AsyncSession, workspace_id: str, item_id: str, photography_section_id: str
) -> TaskStep | None:
    """The open Photography step on the task the integration works on (§6.3 rule)."""
    task = await photography_target_task(session, workspace_id, item_id, photography_section_id)
    if task is None:
        return None
    return await open_photography_step(session, workspace_id, task.client_id, photography_section_id)


async def latest_completed_step_for_item(
    session: AsyncSession, workspace_id: str, item_id: str, photography_section_id: str
) -> TaskStep | None:
    """The most recently completed Photography step on the item's latest task (any state).

    "Most recently" is when it entered COMPLETED, not `updated_at`, which any later write
    (a time mark, a reassignment) moves."""
    task = await latest_primary_task(session, workspace_id, item_id)
    if task is None:
        return None
    completed_at = (
        select(func.max(StepStateRecord.entered_at))
        .where(
            StepStateRecord.step_id == TaskStep.client_id,
            StepStateRecord.state == TaskStepStateEnum.COMPLETED,
            StepStateRecord.is_deleted.is_(False),
        )
        .correlate(TaskStep)
        .scalar_subquery()
    )
    return await session.scalar(
        select(TaskStep)
        .where(
            TaskStep.workspace_id == workspace_id,
            TaskStep.task_id == task.client_id,
            TaskStep.working_section_id == photography_section_id,
            TaskStep.is_deleted.is_(False),
            TaskStep.state == TaskStepStateEnum.COMPLETED,
        )
        .order_by(completed_at.desc().nulls_last(), TaskStep.created_at.desc())
        .limit(1)
    )


async def latest_working_record(session: AsyncSession, workspace_id: str, step_id: str) -> StepStateRecord | None:
    """The step's most recent WORKING record (open or closed): the time a mark applies to."""
    return await session.scalar(
        select(StepStateRecord)
        .where(
            StepStateRecord.workspace_id == workspace_id,
            StepStateRecord.step_id == step_id,
            StepStateRecord.state == TaskStepStateEnum.WORKING,
            StepStateRecord.is_deleted.is_(False),
        )
        .order_by(StepStateRecord.entered_at.desc(), StepStateRecord.created_at.desc())
        .limit(1)
    )


async def open_record_credited_user(ctx: ServiceContext, step_id: str) -> str | None:
    """Who the step's open record is credited to (the creator when no credit was set)."""
    return await ctx.session.scalar(
        select(func.coalesce(StepStateRecord.credited_user_id, StepStateRecord.created_by_id)).where(
            StepStateRecord.workspace_id == ctx.workspace_id,
            StepStateRecord.step_id == step_id,
            StepStateRecord.exited_at.is_(None),
            StepStateRecord.is_deleted.is_(False),
        )
    )


async def take_step_for_photographer(ctx: ServiceContext, step: TaskStep, *, now) -> list:
    """Make the photographer (`ctx.user_id`) the one working `step`, before it is started.

    Assigns the step to them if it is assigned to someone else. If a colleague is running
    it in Manager, their run is paused first, on *their* account (owner-confirmed, stage
    2), so the photographer's own time never inherits theirs. Returns pending events.
    """
    events: list = []
    worker_id = ctx.user_id
    if step.assigned_worker_id != worker_id:
        assigned = await assign_worker_to_step_in_session(
            ctx, task_id=step.task_id, step_id=step.client_id, worker_id=worker_id, now=now
        )
        events.extend(assigned.pending_events)
    if step.state == TaskStepStateEnum.WORKING:
        running_for = await open_record_credited_user(ctx, step.client_id)
        if running_for != worker_id:
            paused = await transition_step_state_in_session(
                ctx,
                task_id=step.task_id,
                step_id=step.client_id,
                new_state=TaskStepStateEnum.PAUSED,
                description="taken over from Session Manager",
                credited_user_id=running_for,
                transition_reason=TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value,
                now=now,
            )
            events.extend(paused.pending_events)
    return events
