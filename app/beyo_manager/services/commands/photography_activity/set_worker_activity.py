"""PUT /api/v1/photography/workers/{workerId}/activity — contract v2 §6.

Session Manager sends the state it wants ("this photographer is now working on X", or on
nothing); this command compares it with what Manager is recording and makes the
difference happen, in **one transaction**. Every change goes through Manager's existing
step services (owner decision D15) — this module only decides *which* service to call:

- pause the integration's current step: `transition_step_state_in_session`
  (WORKING → PAUSED, `transition_reason=active_item_changed`);
- add a Photography step to the task: `add_task_steps_in_session` (reopens a READY task);
- reassign the step to the photographer: `assign_worker_to_step_in_session`;
- start or resume it: `transition_step_state_in_session` (→ WORKING; the core's
  one-active-step rule pauses any other task work the photographer had in Manager).

Lock order (M1, `research/m1_lock_order.md`): activity row → shift → the worker's
WORKING step rows (clock-out's own ordered lock) → whatever the reused services touch.
Every write acts as the photographer, never as a shared service user, because the
one-active-step rule matches records by `ctx.user_id`.

`non_task` (published items, contract §6.4) is Manager's declared state under the pause
reason Session Manager configured (D1): the photographer is clocked in through the
established action if needed (`clock_in_shift_for_user`, D8), and the declaration is opened
by `declare_worker_state`'s own in-session body (`_declare_on_open_shift`), which also
pauses any other task work. Leaving it closes the declaration through
`close_declared_worker_state`'s in-session body (`_close_open_declaration`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.transitions.enums import TransitionReasonEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.services.commands.task_steps.add_task_steps import add_task_steps_in_session
from beyo_manager.services.commands.task_steps.assign_worker_to_step import (
    assign_worker_to_step_in_session,
)
from beyo_manager.services.commands.task_steps.requests import AddTaskStepsRequest, StepInputItem
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.commands.users._clock_worker_shift import (
    _load_open_working_step_rows,
    clock_in_shift_for_user,
    close_stale_open_shift,
    load_open_worker_shift_for_update,
)
from beyo_manager.services.commands.users.close_declared_worker_state import _close_open_declaration
from beyo_manager.services.commands.users.declare_worker_state import (
    DeclareWorkerStateRequest,
    _declare_on_open_shift,
)
from beyo_manager.services.commands.utils.transaction import maybe_begin
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.events import event_bus
from beyo_manager.services.infra.events.worker_shift_realtime import (
    emit_steps_paused,
    emit_worker_shift_state,
)
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.items.resolve_item_ref import (
    ItemRef,
    open_photography_step,
    parse_item_ref,
    photography_target_task,
    resolve_item_ref,
)
from beyo_manager.services.queries.photography_activity._activity_state import (
    ENDED_CHANGED_IN_MANAGER,
    KIND_NON_TASK,
    KIND_PHOTOGRAPHY_TASK,
    is_still_recording,
    serialize_activity_state,
)
from beyo_manager.services.queries.photography_activity._common import (
    load_photographer,
    resolve_photography_section,
)
from beyo_manager.services.queries.photography_activity.list_photography_pause_reasons import (
    eligible_photography_pause_reasons,
)
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord

logger = logging.getLogger(__name__)

APPLIED_STARTED = "started"
APPLIED_RESUMED = "resumed"
APPLIED_SWITCHED = "switched"
APPLIED_PAUSED = "paused"
APPLIED_UNCHANGED = "unchanged"
APPLIED_STALE_IGNORED = "stale_ignored"
APPLIED_ENDED = "ended"

# The reason written on the acknowledgment obligation of a step this integration adds.
ADDED_STEP_REASON = "Photography started from Session Manager"


# ----------------------------------------------------------------------------- request


class _ActivityBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    instanceId: str = Field(min_length=1, max_length=64)
    sequence: StrictInt = Field(ge=1)
    intent: Literal["set", "heartbeat"]
    takeOver: StrictBool = False
    sessionRef: str | None = Field(default=None, max_length=128)
    observedAt: datetime | None = None
    # Required, and may be null ("working on nothing").
    activity: dict | None


DESCRIPTION_MAX_LENGTH = 512


@dataclass(frozen=True)
class DesiredActivity:
    kind: str
    item_ref: ItemRef | None
    pause_reason_id: str | None = None
    description: str | None = None


@dataclass
class _Effects:
    """What to tell clients once the transaction has committed."""

    events: list = field(default_factory=list)
    paused_step_ids: list[str] = field(default_factory=list)
    shift_changed: bool = False


@dataclass(frozen=True)
class ActivityRequest:
    instance_id: str
    sequence: int
    intent: str
    take_over: bool
    session_ref: str | None
    observed_at: datetime | None
    desired: DesiredActivity | None


def parse_activity_request(raw: object) -> ActivityRequest:
    """Contract §6.2 body → `ActivityRequest`; any shape error is 422 `INVALID_REQUEST`."""
    if not isinstance(raw, dict):
        raise ValidationError("INVALID_REQUEST: the body must be a JSON object.")
    try:
        body = _ActivityBody.model_validate(raw)
    except PydanticValidationError as exc:
        fields = ", ".join(sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()}))
        raise ValidationError(f"INVALID_REQUEST: invalid or missing field(s): {fields}.") from exc
    return ActivityRequest(
        instance_id=body.instanceId,
        sequence=body.sequence,
        intent=body.intent,
        take_over=body.takeOver,
        session_ref=body.sessionRef,
        observed_at=body.observedAt,
        desired=_parse_desired(body.activity),
    )


def _parse_desired(activity: dict | None) -> DesiredActivity | None:
    if activity is None:
        return None
    kind = activity.get("kind")
    if kind == KIND_PHOTOGRAPHY_TASK:
        if activity.get("pauseReasonId") is not None:
            raise ValidationError("INVALID_REQUEST: pauseReasonId must be absent for photography_task.")
        if activity.get("description") is not None:
            raise ValidationError("INVALID_REQUEST: description is only accepted for non_task.")
        item = activity.get("item")
        if not isinstance(item, dict):
            raise ValidationError("INVALID_REQUEST: photography_task needs an item.")
        return DesiredActivity(kind=kind, item_ref=parse_item_ref(item))
    if kind == KIND_NON_TASK:
        pause_reason_id = activity.get("pauseReasonId")
        if not isinstance(pause_reason_id, str) or not pause_reason_id.strip():
            raise ValidationError("INVALID_REQUEST: non_task needs a pauseReasonId.")
        item = activity.get("item")
        if item is not None and not isinstance(item, dict):
            raise ValidationError("INVALID_REQUEST: item must be an object.")
        description = activity.get("description")
        if description is not None:
            if not isinstance(description, str):
                raise ValidationError("INVALID_REQUEST: description must be a string.")
            description = description.strip() or None
            if description is not None and len(description) > DESCRIPTION_MAX_LENGTH:
                raise ValidationError(
                    f"INVALID_REQUEST: description is longer than {DESCRIPTION_MAX_LENGTH} characters."
                )
        return DesiredActivity(
            kind=kind,
            item_ref=parse_item_ref(item) if item is not None else None,
            pause_reason_id=pause_reason_id.strip(),
            description=description,
        )
    raise ValidationError("INVALID_REQUEST: activity.kind must be photography_task or non_task.")


# ----------------------------------------------------------------------------- command


async def set_worker_activity(ctx: ServiceContext) -> dict:
    effects = _Effects()
    # One transaction from the first statement: the key check reads the database, and a
    # read before `maybe_begin` would autobegin a transaction this block then only joins.
    async with maybe_begin(ctx.session):
        ctx = await authenticate_session_manager(ctx)
        worker_id = ctx.incoming_data.get("worker_id") or ""
        request = parse_activity_request(ctx.incoming_data.get("body"))
        section = await resolve_photography_section(ctx.session, ctx.workspace_id)
        worker = await load_photographer(ctx.session, ctx.workspace_id, worker_id, section.client_id)
        # Every write acts as the photographer (M1: never a shared service user).
        worker_ctx = replace(
            ctx,
            identity={
                "user_id": worker.client_id,
                "workspace_id": ctx.workspace_id,
                "username": worker.username,
            },
            incoming_data={},
        )
        now = ctx.now
        logger.info(
            "photography_activity.request | workspace_id=%s worker_id=%s instance_id=%s "
            "sequence=%s intent=%s observed_at=%s",
            ctx.workspace_id, worker_id, request.instance_id, request.sequence,
            request.intent, request.observed_at,
        )

        row = await _lock_activity_row(ctx, worker_id, now)
        # Read the clock again now that the lock is held. `ctx.now` was stamped when the
        # request arrived; a request that waited behind another one for this worker would
        # otherwise close that one's records *before* they began (a check-constraint
        # violation, measured by the concurrency test). `max` keeps an explicit `now`.
        now = max(now, datetime.now(timezone.utc))
        shift = await load_open_worker_shift_for_update(ctx.session, ctx.workspace_id, worker_id)
        await _load_open_working_step_rows(ctx.session, ctx.workspace_id, worker_id)
        if request.intent == "set":
            # A shift past its work-day end is closed at that boundary first, as every
            # Manager shift command does (`declare_worker_state`, clock-in); the work this
            # request records belongs to today. A heartbeat stays read-only.
            stale = await close_stale_open_shift(ctx.session, ctx.workspace_id, worker_id, shift, now)
            if stale is not None:
                shift = None
                effects.paused_step_ids.extend(stale.paused_step_ids)
                effects.shift_changed = True

        # Manager may have stopped the activity without us (a manager paused or completed
        # the step, clock-out, task deleted): end the pointer. Manager's records stand.
        if row.kind is not None and not await is_still_recording(ctx.session, row):
            _end_pointer(row, ENDED_CHANGED_IN_MANAGER, now)

        applied = await _apply(worker_ctx, row, request, section, shift, now, effects)
        row.updated_at = now

        item = await ctx.session.get(Item, row.item_id) if row.item_id else None
        state = serialize_activity_state(
            worker_id, row, item=item, recording=row.kind is not None, observed_at=now
        )

    if effects.events:
        await event_bus.dispatch(effects.events)
    if effects.shift_changed:
        await emit_worker_shift_state(ctx.session, ctx.workspace_id, worker_id)
    await emit_steps_paused(ctx.workspace_id, effects.paused_step_ids)
    return {"applied": applied, "activity": state}


async def _lock_activity_row(ctx: ServiceContext, worker_id: str, now: datetime) -> PhotographyWorkerActivity:
    """Create the worker's pointer row on first use, then lock it (the outermost lock)."""
    await ctx.session.execute(
        insert(PhotographyWorkerActivity)
        .values(workspace_id=ctx.workspace_id, worker_id=worker_id, created_at=now, updated_at=now)
        .on_conflict_do_nothing(constraint="uq_photography_worker_activities_worker")
    )
    return (
        await ctx.session.execute(
            select(PhotographyWorkerActivity)
            .where(
                PhotographyWorkerActivity.workspace_id == ctx.workspace_id,
                PhotographyWorkerActivity.worker_id == worker_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


def _end_pointer(row: PhotographyWorkerActivity, reason: str, now: datetime) -> None:
    logger.info(
        "photography_activity.ended | workspace_id=%s worker_id=%s kind=%s step_id=%s reason=%s",
        row.workspace_id, row.worker_id, row.kind, row.step_id, reason,
    )
    _clear_target(row)
    row.ended_at = now
    row.ended_reason = reason


def _clear_target(row: PhotographyWorkerActivity) -> None:
    row.kind = None
    row.item_id = None
    row.item_ref_snapshot = None
    row.step_id = None
    row.declared_record_id = None
    row.pause_reason_id = None
    row.activated_at = None


async def _apply(
    ctx: ServiceContext,
    row: PhotographyWorkerActivity,
    request: ActivityRequest,
    section: WorkingSection,
    shift: UserShiftStateRecord | None,
    now: datetime,
    effects: _Effects,
) -> str:
    is_owner = row.owner_instance_id == request.instance_id

    # Ordering (§6.2): a sequence at or below the owner's last is a late duplicate or retry.
    if is_owner and row.last_sequence is not None and request.sequence <= row.last_sequence:
        return APPLIED_STALE_IGNORED

    # Ownership (§6.6). A non-owner may act only on a photographer's own action
    # (`takeOver`) or when nothing is running; a heartbeat never takes over.
    if not is_owner and row.owner_instance_id is not None:
        if request.intent == "heartbeat" or (row.kind is not None and not request.take_over):
            raise ConflictError(
                "INSTANCE_SUPERSEDED: this photographer's activity is owned by another Session Manager instance."
            )

    if request.intent == "heartbeat":
        # A heartbeat never transitions anything (§6.5).
        if not is_owner:
            return APPLIED_ENDED if row.kind is None else APPLIED_UNCHANGED
        row.last_sequence = request.sequence
        if row.kind is None:
            return APPLIED_ENDED
        row.last_heartbeat_at = now
        return APPLIED_UNCHANGED

    row.owner_instance_id = request.instance_id
    row.last_sequence = request.sequence
    row.session_ref = request.session_ref
    # `ended` reports a stop the client did not ask for; a successful `set` clears it.
    row.ended_at = None
    row.ended_reason = None

    desired = request.desired
    if desired is None:
        if row.kind is None:
            return APPLIED_UNCHANGED
        await _release(ctx, row, description="left session", now=now, effects=effects)
        _clear_target(row)
        row.last_heartbeat_at = now
        return APPLIED_PAUSED

    if desired.kind == KIND_NON_TASK:
        return await _acquire_non_task(ctx, row, desired, section, shift, now, effects)
    return await _acquire_photography_task(ctx, row, desired, section, now, effects)


async def _release(
    ctx: ServiceContext,
    row: PhotographyWorkerActivity,
    *,
    description: str,
    now: datetime,
    effects: _Effects,
) -> None:
    """Stop what the integration is recording: pause its Photography step with Manager's
    "changed active item", or close its declared state."""
    if row.kind == KIND_PHOTOGRAPHY_TASK:
        step = await ctx.session.get(TaskStep, row.step_id)
        result = await transition_step_state_in_session(
            ctx,
            task_id=step.task_id,
            step_id=step.client_id,
            new_state=TaskStepStateEnum.PAUSED,
            description=description,
            transition_reason=TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value,
            now=now,
        )
        effects.events.extend(result.pending_events)
        return
    await _close_open_declaration(ctx, ctx.user_id, now)
    effects.shift_changed = True


async def _acquire_photography_task(
    ctx: ServiceContext,
    row: PhotographyWorkerActivity,
    desired: DesiredActivity,
    section: WorkingSection,
    now: datetime,
    effects: _Effects,
) -> str:
    item = await resolve_item_ref(ctx.session, ctx.workspace_id, desired.item_ref)
    if item is None:
        raise NotFound("ITEM_NOT_FOUND: no live item matches this reference.")
    task = await photography_target_task(ctx.session, ctx.workspace_id, item.client_id, section.client_id)
    if task is None:
        raise ConflictError(
            "NO_PHOTOGRAPHY_TASK: the item has no unfinished task to record Photography on."
        )
    # Already recording this item (the pointer was re-checked against Manager above, so
    # its step is still WORKING for this worker): refresh the heartbeat only.
    if row.kind == KIND_PHOTOGRAPHY_TASK and row.item_id == item.client_id:
        row.last_heartbeat_at = now
        return APPLIED_UNCHANGED
    step = await open_photography_step(ctx.session, ctx.workspace_id, task.client_id, section.client_id)

    switched = row.kind is not None
    if switched:
        identifier = item.article_number or item.sku or item.client_id
        await _release(
            ctx, row, description=f"switched to {identifier}", now=now, effects=effects,
        )

    worker_id = ctx.user_id
    was_paused = False
    if step is None:
        added = await add_task_steps_in_session(
            ctx,
            AddTaskStepsRequest(
                task_id=task.client_id,
                steps=[
                    StepInputItem(
                        working_section_id=section.client_id,
                        worker_id=worker_id,
                        reason=ADDED_STEP_REASON,
                    )
                ],
            ),
            now=now,
        )
        effects.events.extend(added.pending_events)
        step = added.created_steps[0]
        logger.info(
            "photography_activity.step_added | workspace_id=%s worker_id=%s task_id=%s step_id=%s",
            ctx.workspace_id, worker_id, task.client_id, step.client_id,
        )
    elif step.assigned_worker_id != worker_id:
        assigned = await assign_worker_to_step_in_session(
            ctx, task_id=task.client_id, step_id=step.client_id, worker_id=worker_id, now=now
        )
        effects.events.extend(assigned.pending_events)

    if step.state == TaskStepStateEnum.WORKING:
        running_for = await _open_record_credited_user(ctx, step.client_id)
        if running_for != worker_id:
            # Someone else is working this step in Manager: stop their run first, credited
            # to them, so the photographer's own start does not inherit their time.
            result = await transition_step_state_in_session(
                ctx,
                task_id=task.client_id,
                step_id=step.client_id,
                new_state=TaskStepStateEnum.PAUSED,
                description="taken over from Session Manager",
                credited_user_id=running_for,
                transition_reason=TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value,
                now=now,
            )
            effects.events.extend(result.pending_events)
    else:
        was_paused = step.state == TaskStepStateEnum.PAUSED

    if step.state != TaskStepStateEnum.WORKING:
        result = await transition_step_state_in_session(
            ctx,
            task_id=task.client_id,
            step_id=step.client_id,
            new_state=TaskStepStateEnum.WORKING,
            now=now,
        )
        effects.events.extend(result.pending_events)

    row.kind = KIND_PHOTOGRAPHY_TASK
    row.item_id = item.client_id
    row.item_ref_snapshot = {
        "itemId": desired.item_ref.item_id,
        "articleNumber": desired.item_ref.article_number,
        "sku": desired.item_ref.sku,
    }
    row.step_id = step.client_id
    row.declared_record_id = None
    row.pause_reason_id = None
    row.activated_at = now
    row.last_heartbeat_at = now
    if switched:
        return APPLIED_SWITCHED
    return APPLIED_RESUMED if was_paused else APPLIED_STARTED


async def _open_record_credited_user(ctx: ServiceContext, step_id: str) -> str | None:
    return await ctx.session.scalar(
        select(func.coalesce(StepStateRecord.credited_user_id, StepStateRecord.created_by_id)).where(
            StepStateRecord.workspace_id == ctx.workspace_id,
            StepStateRecord.step_id == step_id,
            StepStateRecord.exited_at.is_(None),
            StepStateRecord.is_deleted.is_(False),
        )
    )


async def _acquire_non_task(
    ctx: ServiceContext,
    row: PhotographyWorkerActivity,
    desired: DesiredActivity,
    section: WorkingSection,
    shift: UserShiftStateRecord | None,
    now: datetime,
    effects: _Effects,
) -> str:
    """Contract §6.4: record non-task time under Session Manager's configured reason."""
    worker_id = ctx.user_id
    reasons = await eligible_photography_pause_reasons(
        ctx.session, ctx.workspace_id, section.client_id, worker_id, pause_reason_id=desired.pause_reason_id
    )
    if not reasons:
        raise ValidationError(
            "PAUSE_REASON_INVALID: the pause reason does not exist, is not personal, "
            "or is not allowed for this photographer in Photography."
        )
    # An item Manager cannot match is accepted (scenario 12): the time is recorded without
    # an item link and Session Manager's identifiers go into the description.
    item = None
    snapshot = None
    if desired.item_ref is not None:
        item = await resolve_item_ref(ctx.session, ctx.workspace_id, desired.item_ref)
        snapshot = {
            "itemId": desired.item_ref.item_id,
            "articleNumber": desired.item_ref.article_number,
            "sku": desired.item_ref.sku,
        }
    identifier = None
    if desired.item_ref is not None:
        identifier = ((item.article_number or item.sku) if item is not None else None) or desired.item_ref.describe()
    description = desired.description
    if description is None and identifier is not None:
        description = f"photographing {identifier}"
    if description is None and reasons[0].requires_description:
        raise ValidationError(
            "INVALID_REQUEST: this pause reason requires a description; send description or item."
        )

    # Already recording exactly this: refresh the heartbeat only.
    if (
        row.kind == KIND_NON_TASK
        and row.pause_reason_id == desired.pause_reason_id
        and row.item_ref_snapshot == snapshot
        and await ctx.session.scalar(
            select(UserDeclaredStateRecord.description).where(
                UserDeclaredStateRecord.client_id == row.declared_record_id
            )
        )
        == description
    ):
        row.last_heartbeat_at = now
        return APPLIED_UNCHANGED

    switched = row.kind is not None
    if switched:
        await _release(
            ctx, row, description=f"switched to {identifier or 'non-task work'}", now=now, effects=effects,
        )

    if shift is None:
        # D8: not clocked in → Manager's ordinary clock-in, as a task start would do.
        effects.paused_step_ids.extend(
            await clock_in_shift_for_user(ctx.session, ctx.workspace_id, worker_id, now, changed_by_id=worker_id)
        )
        logger.info(
            "photography_activity.clocked_in | workspace_id=%s worker_id=%s", ctx.workspace_id, worker_id
        )
    declared, _, paused_rows, _ = await _declare_on_open_shift(
        ctx,
        DeclareWorkerStateRequest(pause_reason_id=desired.pause_reason_id, description=description),
        worker_id,
        now,
    )
    effects.paused_step_ids.extend(step.client_id for _, step, _ in paused_rows)
    effects.shift_changed = True

    row.kind = KIND_NON_TASK
    row.item_id = item.client_id if item is not None else None
    row.item_ref_snapshot = snapshot
    row.step_id = None
    row.declared_record_id = declared.client_id
    row.pause_reason_id = desired.pause_reason_id
    row.activated_at = now
    row.last_heartbeat_at = now
    return APPLIED_SWITCHED if switched else APPLIED_STARTED
