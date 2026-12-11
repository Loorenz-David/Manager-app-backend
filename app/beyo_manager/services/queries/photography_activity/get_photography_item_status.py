"""GET /api/v1/photography/items/status?itemId|articleNumber|sku — contract v2 §5.4."""

from __future__ import annotations

from sqlalchemy import select

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.items.resolve_item_ref import (
    latest_primary_task,
    open_photography_step,
    parse_item_ref,
    photography_target_task,
    resolve_item_ref,
)
from beyo_manager.services.queries.photography_activity._common import resolve_photography_section

STATUS_OPEN = "open"
STATUS_ADDABLE = "addable"
STATUS_UNAVAILABLE = "unavailable"


async def get_photography_item_status(ctx: ServiceContext) -> dict:
    """What a `photography_task` activity would do with this item, without doing it."""
    ctx = await authenticate_session_manager(ctx)
    ref = parse_item_ref(ctx.incoming_data)
    item = await resolve_item_ref(ctx.session, ctx.workspace_id, ref)
    if item is None:
        raise NotFound("ITEM_NOT_FOUND: no live item matches this reference.")
    section = await resolve_photography_section(ctx.session, ctx.workspace_id)

    task = await photography_target_task(ctx.session, ctx.workspace_id, item.client_id, section.client_id)
    step = None
    if task is not None:
        step = await open_photography_step(ctx.session, ctx.workspace_id, task.client_id, section.client_id)
        status = STATUS_OPEN if step is not None else STATUS_ADDABLE
    else:
        status = STATUS_UNAVAILABLE
        task = await latest_primary_task(ctx.session, ctx.workspace_id, item.client_id)

    completed_before = False
    if task is not None:
        completed_before = (
            await ctx.session.scalar(
                select(TaskStep.client_id)
                .where(
                    TaskStep.workspace_id == ctx.workspace_id,
                    TaskStep.task_id == task.client_id,
                    TaskStep.working_section_id == section.client_id,
                    TaskStep.is_deleted.is_(False),
                    TaskStep.state == TaskStepStateEnum.COMPLETED,
                )
                .limit(1)
            )
        ) is not None

    return {
        "itemId": item.client_id,
        "photography": {
            "status": status,
            "completedBefore": completed_before,
            "photographyRef": step.client_id if step is not None else None,
            "stepState": step.state.value if step is not None else None,
            "taskState": task.state.value if task is not None else None,
        },
    }
