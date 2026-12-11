"""POST /api/v1/photography/items/complete — contract v2 §7.

Session Manager sends it after **every** successful publication (D17); Manager decides
whether anything is open. The step is completed through `transition_step_state_in_session`
(D15), so Manager's completion rules all apply: the task becomes READY when this was its
last open step, the dependency cascade runs, analytics and notifications fire.

A paused or pending step cannot go straight to COMPLETED (Manager's transition rules), so
it passes through WORKING at the same instant — exactly what a worker does by hand in
Manager. That start obeys Manager's one-active-step rule and would pause the
photographer's *other* running step. When that step is the one this integration is
recording for them (they are already on another item in Session Manager), it is resumed
at the same instant, so publishing one item never stops the time on the next.

`markTimeInaccurate` (D18) marks the step's time in the same transaction: on the
completing transition itself (`mark_closing_record_inaccurate`, as the worker app's
"complete, time was wrong" does), or, for an already completed step, on its latest
WORKING record (`mark_step_time_inaccurate_in_session`).
"""

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from pydantic import ValidationError as PydanticValidationError

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.services.commands.photography_activity._connection_lost import (
    heartbeat_expired,
    stop_lost_activity,
)
from beyo_manager.services.commands.photography_activity._photography_step import (
    NOT_OPEN_STEP_STATES,
    latest_completed_step_for_item,
    latest_working_record,
    no_photography_task,
    open_step_for_item,
    step_named_by_ref,
    take_step_for_photographer,
)
from beyo_manager.services.commands.photography_activity._request import (
    end_pointer,
    load_photographer_context,
    lock_worker,
)
from beyo_manager.services.commands.task_steps.mark_step_time_inaccurate import (
    mark_step_time_inaccurate_in_session,
)
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.commands.utils.transaction import maybe_begin
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.events import event_bus
from beyo_manager.services.infra.events.worker_shift_realtime import (
    emit_steps_paused,
    emit_worker_shift_state,
)
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.items.resolve_item_ref import parse_item_ref, resolve_item_ref
from beyo_manager.services.queries.photography_activity._activity_state import (
    ENDED_COMPLETED,
    KIND_PHOTOGRAPHY_TASK,
    is_still_recording,
)

logger = logging.getLogger(__name__)

RESULT_COMPLETED = "completed"
RESULT_ALREADY_COMPLETED = "already_completed"


class _CompleteBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    workerId: str = Field(min_length=1, max_length=64)
    item: dict
    photographyRef: str | None = Field(default=None, max_length=64)
    markTimeInaccurate: StrictBool = False
    instanceId: str | None = Field(default=None, max_length=64)
    sessionRef: str | None = Field(default=None, max_length=128)


def parse_complete_body(raw: object) -> _CompleteBody:
    if not isinstance(raw, dict):
        raise ValidationError("INVALID_REQUEST: the body must be a JSON object.")
    try:
        return _CompleteBody.model_validate(raw)
    except PydanticValidationError as exc:
        fields = ", ".join(sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()}))
        raise ValidationError(f"INVALID_REQUEST: invalid or missing field(s): {fields}.") from exc


async def complete_photography(ctx: ServiceContext) -> dict:
    events: list = []
    # One transaction from the first statement (see `set_worker_activity`).
    async with maybe_begin(ctx.session):
        ctx = await authenticate_session_manager(ctx)
        body = parse_complete_body(ctx.incoming_data.get("body"))
        ref = parse_item_ref(body.item)
        photographer = await load_photographer_context(ctx, body.workerId)
        worker_ctx, section = photographer.ctx, photographer.section
        locks = await lock_worker(ctx, body.workerId)
        row, now = locks.row, locks.now
        lost = None
        if heartbeat_expired(row, now):
            # Cut an expired activity at its last heartbeat first (§6.5), so a completion
            # never books the silent gap as Photography time.
            lost = await stop_lost_activity(ctx.session, row, locks.shift, now)
            events.extend(lost.events)

        item = await resolve_item_ref(ctx.session, ctx.workspace_id, ref)
        if item is None:
            raise NotFound("ITEM_NOT_FOUND: no live item matches this reference.")
        photography_ref = (body.photographyRef or "").strip() or None
        if photography_ref is not None:
            step = await step_named_by_ref(ctx.session, ctx.workspace_id, item.client_id, section.client_id, photography_ref)
        else:
            step = await open_step_for_item(ctx.session, ctx.workspace_id, item.client_id, section.client_id)
            if step is None:
                step = await latest_completed_step_for_item(
                    ctx.session, ctx.workspace_id, item.client_id, section.client_id
                )
        if step is None:
            logger.info(
                "photography_activity.complete_nothing_to_complete | workspace_id=%s item_id=%s instance_id=%s",
                ctx.workspace_id, item.client_id, body.instanceId,
            )
            raise no_photography_task()

        if step.state in NOT_OPEN_STEP_STATES:
            raise ConflictError(f"STEP_NOT_OPEN: the Photography step is {step.state.value} in Manager.")

        if step.state == TaskStepStateEnum.COMPLETED:
            result = RESULT_ALREADY_COMPLETED
            if body.markTimeInaccurate and not step.recorded_time_marked_wrong:
                record = await latest_working_record(ctx.session, ctx.workspace_id, step.client_id)
                if record is not None:
                    marked = await mark_step_time_inaccurate_in_session(worker_ctx, record_id=record.client_id, now=now)
                    events.extend(marked.pending_events)
        else:
            result = RESULT_COMPLETED
            events.extend(
                await _complete_open_step(worker_ctx, row, step, mark_inaccurate=body.markTimeInaccurate, now=now)
            )

        if row.kind == KIND_PHOTOGRAPHY_TASK and row.step_id == step.client_id:
            end_pointer(row, ENDED_COMPLETED, now)
            row.updated_at = now
        task = await ctx.session.get(Task, step.task_id)
        logger.info(
            "photography_activity.complete | workspace_id=%s worker_id=%s item_id=%s step_id=%s result=%s "
            "mark_inaccurate=%s instance_id=%s session_ref=%s",
            ctx.workspace_id, body.workerId, item.client_id, step.client_id, result,
            body.markTimeInaccurate, body.instanceId, body.sessionRef,
        )
        response = {
            "result": result,
            "itemId": item.client_id,
            "photographyRef": step.client_id,
            "timeMarkedInaccurate": bool(step.recorded_time_marked_wrong),
            "task": {"state": task.state.value},
        }

    if events:
        await event_bus.dispatch(events)
    if lost is not None and lost.shift_changed:
        await emit_worker_shift_state(ctx.session, ctx.workspace_id, body.workerId)
        await emit_steps_paused(ctx.workspace_id, lost.paused_step_ids)
    return response


async def _complete_open_step(ctx: ServiceContext, row, step: TaskStep, *, mark_inaccurate: bool, now) -> list:
    events: list = []
    # The step this integration is recording for the photographer on *another* item, if
    # Manager still records it: the start below would pause it (one-active-step rule).
    other_step_id = None
    if row.kind == KIND_PHOTOGRAPHY_TASK and row.step_id != step.client_id and await is_still_recording(ctx.session, row):
        other_step_id = row.step_id

    # The time is credited to `workerId`: reassign the step, and stop a colleague's run on
    # their own account first, exactly as starting it through the activity endpoint does.
    events.extend(await take_step_for_photographer(ctx, step, now=now))
    if step.state != TaskStepStateEnum.WORKING:
        started = await transition_step_state_in_session(
            ctx, task_id=step.task_id, step_id=step.client_id, new_state=TaskStepStateEnum.WORKING, now=now,
        )
        events.extend(started.pending_events)
    completed = await transition_step_state_in_session(
        ctx,
        task_id=step.task_id,
        step_id=step.client_id,
        new_state=TaskStepStateEnum.COMPLETED,
        mark_closing_record_inaccurate=mark_inaccurate,
        now=now,
    )
    events.extend(completed.pending_events)

    if other_step_id is not None:
        other = await ctx.session.get(TaskStep, other_step_id)
        if other is not None and other.state == TaskStepStateEnum.PAUSED:
            resumed = await transition_step_state_in_session(
                ctx, task_id=other.task_id, step_id=other.client_id, new_state=TaskStepStateEnum.WORKING, now=now,
            )
            events.extend(resumed.pending_events)
    return events
