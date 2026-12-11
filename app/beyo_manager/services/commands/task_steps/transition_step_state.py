"""CMD-12: the single-step state transition — the in-session implementation and its endpoint."""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select

from beyo_manager.domain.execution.enums import TaskType
from beyo_manager.domain.execution.payloads.notification import NotificationPayload
from beyo_manager.domain.task_steps.constants import TERMINAL_STEP_STATES
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.notification_labels import resolve_item_label_for_task
from beyo_manager.domain.tasks.notification_targets import resolve_task_notification_targets
from beyo_manager.domain.tasks.serializers import serialize_step_state_record_light
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
from beyo_manager.services.commands.task_step_acknowledgments.mark_step_obligations_acknowledged import (
    mark_step_obligations_acknowledged,
)
from beyo_manager.services.commands.task_steps._step_transition_core import _apply_step_transition
from beyo_manager.services.commands.stock_report.sync_task_stock_assignments import (
    sync_task_stock_assignments,
)
from beyo_manager.services.commands.items.settle_finished_task_upholstery import (
    settle_finished_task_upholstery,
)
from beyo_manager.services.commands.task_steps.requests import parse_transition_step_state_request
from beyo_manager.services.commands.utils.transaction import maybe_begin
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.events import event_bus
from beyo_manager.services.infra.events.build_event import build_workspace_event
from beyo_manager.services.infra.events.domain_event import BatchWorkspaceEvent, WorkspaceEvent
from beyo_manager.services.infra.execution.task_factory import create_instant_task
from beyo_manager.services.pause_reasons.eligibility import assert_pause_reason_eligible


_ALLOWED_TRANSITIONS: dict[TaskStepStateEnum, set[TaskStepStateEnum]] = {
    TaskStepStateEnum.PENDING:      {TaskStepStateEnum.WORKING},
    TaskStepStateEnum.WORKING:      {
        TaskStepStateEnum.PAUSED,
        TaskStepStateEnum.COMPLETED, TaskStepStateEnum.FAILED,
        TaskStepStateEnum.CANCELLED
    },
    TaskStepStateEnum.PAUSED:       {
        TaskStepStateEnum.WORKING,
        TaskStepStateEnum.FAILED, TaskStepStateEnum.CANCELLED
    },
    TaskStepStateEnum.COMPLETED:    set(),
    TaskStepStateEnum.SKIPPED:      set(),
    TaskStepStateEnum.FAILED:       set(),
    TaskStepStateEnum.CANCELLED:    set(),
    TaskStepStateEnum.BLOCKED:      set(),
}


def _resolve_transition_credit_user_id(ctx: ServiceContext, request) -> str:
    return request.credited_user_id or ctx.user_id


def _completed_the_whole_task(task_became_ready: bool, new_state: TaskStepStateEnum) -> bool:
    """True when this transition finished the whole task.

    Requires both that the transition flipped the task to READY (this step was the
    last still-open one) AND that the step's terminal state was COMPLETED — a
    SKIPPED/FAILED/CANCELLED close can also make a task READY, but that is not a
    completion. Not derived from ``sequence_order``. Single-sourced here and reused
    by the batch path so the two mirrored commands cannot drift.
    """
    return task_became_ready and new_state == TaskStepStateEnum.COMPLETED


@dataclass
class StepStateTransitionResult:
    """What `transition_step_state_in_session` did, for the caller to commit and dispatch."""
    step: TaskStep
    task: Task
    new_record: StepStateRecord
    task_became_ready: bool
    pending_events: list = field(default_factory=list)


async def transition_step_state_in_session(
    ctx: ServiceContext,
    *,
    task_id: str,
    step_id: str,
    new_state: TaskStepStateEnum,
    pause_reason_id: str | None = None,
    description: str | None = None,
    credited_user_id: str | None = None,
    mark_closing_record_inaccurate: bool = False,
    transition_reason: str | None = None,
    now: datetime | None = None,
) -> StepStateTransitionResult:
    """The single-step transition, inside the caller's transaction.

    The one implementation behind `transition_step_state` (the worker app / manager UI
    endpoint) and every other caller that changes one step's state on behalf of a worker
    (e.g. the Session Manager integration). It validates the transition, runs the shared
    per-step core `_apply_step_transition`, then the command-level work the core leaves to
    its caller: acknowledging obligations on ->WORKING, step-pin and task-state
    notifications, and the stock-report and upholstery settlement on a task-state change.

    It opens no transaction and dispatches nothing: the caller owns `maybe_begin` and must
    `event_bus.dispatch(result.pending_events)` after the commit.

    `transition_reason` types a system-controlled transition (`TransitionReasonEnum`); a
    worker-driven one passes `pause_reason_id` instead. `now` defaults to the current time.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    old_task_state = None
    stock_report_events: list = []
    upholstery_settle_events: list = []

    # 1. Fetch step (scope: task_id + workspace_id)
    step_result = await ctx.session.execute(
        select(TaskStep).where(
            TaskStep.workspace_id == ctx.workspace_id,
            TaskStep.client_id == step_id,
            TaskStep.task_id == task_id,
            TaskStep.is_deleted.is_(False),
        )
    )
    step = step_result.scalar_one_or_none()
    if step is None:
        raise NotFound("Task step not found.")

    # 2. Validate transition
    if step.state in TERMINAL_STEP_STATES:
        raise ConflictError(
            f"Step is in terminal state {step.state.value} — no further transitions allowed."
        )
    allowed = _ALLOWED_TRANSITIONS.get(step.state, set())
    if new_state not in allowed:
        raise ValidationError(
            f"Cannot transition step from {step.state.value} to {new_state.value}."
        )

    # 3. Fetch task
    task_result = await ctx.session.execute(
        select(Task).where(
            Task.workspace_id == ctx.workspace_id,
            Task.client_id == step.task_id,
            Task.is_deleted.is_(False),
        )
    )
    task = task_result.scalar_one_or_none()
    if task is None:
        raise NotFound("Task not found.")
    old_task_state = task.state

    pause_reason = None
    credited_user_id = credited_user_id or ctx.user_id
    if pause_reason_id is not None:
        pause_reason = await ctx.session.scalar(
            select(PauseReason).where(
                PauseReason.workspace_id == ctx.workspace_id,
                PauseReason.client_id == pause_reason_id,
                PauseReason.is_deleted.is_(False),
            )
        )
        if pause_reason is None:
            raise NotFound("Pause reason not found.")
        if pause_reason.requires_description and not (description or "").strip():
            raise ValidationError("A description is required for the selected pause reason.")
        await assert_pause_reason_eligible(
            ctx.session,
            workspace_id=ctx.workspace_id,
            pause_reason_id=pause_reason.client_id,
            target_user_ids=[credited_user_id],
            target_working_section_ids=[step.working_section_id],
        )

    # 4. The step's open StepStateRecord (closed by the core)
    open_record_result = await ctx.session.execute(
        select(StepStateRecord).where(
            StepStateRecord.workspace_id == ctx.workspace_id,
            StepStateRecord.step_id == step.client_id,
            StepStateRecord.exited_at.is_(None),
        )
    )
    closing_record = open_record_result.scalar_one_or_none()
    if closing_record is None:
        raise ConflictError("No open state record found for this step.")

    # 5. The per-step body, shared with every other driver: auto-pause of the worker's other
    # WORKING step, record close/open, inaccurate-time flag, time settlement, task
    # advance/READY, dependency cascade, upholstery-installation hook, analytics outbox.
    applied = await _apply_step_transition(
        ctx,
        step,
        task,
        closing_record,
        new_state=new_state,
        pause_reason_id=pause_reason_id,
        description=description,
        credited_user_id=credited_user_id,
        now=now,
        transition_reason=transition_reason,
        mark_closing_record_inaccurate=mark_closing_record_inaccurate,
    )
    new_record = applied.new_record
    new_record.pause_reason = pause_reason  # already validated above; the response serializer reads it

    # 6. Command-level work the core leaves to its caller.
    if new_state == TaskStepStateEnum.WORKING:
        # Starting the work fulfills any reassignment: acknowledge all
        # still-pending obligations for this step.
        await mark_step_obligations_acknowledged(
            ctx.session,
            workspace_id=ctx.workspace_id,
            step_ids=[step.client_id],
            now=now,
        )

    step_pin_user_ids = applied.step_pin_user_ids
    item_label = await resolve_item_label_for_task(ctx.session, task.client_id)
    item_suffix = f" · {item_label}" if item_label else ""
    if step_pin_user_ids:
        await create_instant_task(
            session=ctx.session,
            task_type=TaskType.CREATE_NOTIFICATIONS,
            payload=asdict(NotificationPayload(
                notification_type="task_step_state_changed",
                user_ids=step_pin_user_ids,
                title="Step state changed",
                body=f'"{step.working_section_name_snapshot or "step"}" · task #{task.task_scalar_id}{item_suffix}',
                entity_type="task_step",
                entity_client_id=step.client_id,
                task_client_id=task.client_id,
                exclude_viewing=[{"entity_type": "task_step", "entity_client_id": step.client_id}],
            )),
        )
    if task.state != old_task_state:
        actor = ctx.identity.get("username") or "someone"
        task_pin_user_ids = list(
            await resolve_task_notification_targets(
                ctx.session,
                ctx.workspace_id,
                task.client_id,
                task.created_by_id,
                ctx.user_id,
                {"state": task.state.value},
            )
        )
        if task_pin_user_ids:
            await create_instant_task(
                session=ctx.session,
                task_type=TaskType.CREATE_NOTIFICATIONS,
                payload=asdict(NotificationPayload(
                    notification_type="task_state_changed",
                    user_ids=task_pin_user_ids,
                    title=f"Task #{task.task_scalar_id} {task.state.value}",
                    body=f"#{task.task_scalar_id}{item_suffix} · by {actor}",
                    entity_type="task",
                    entity_client_id=task.client_id,
                    exclude_viewing=[{"entity_type": "task", "entity_client_id": task.client_id}],
                )),
            )

    # MC-2 S1 — after this command's last write to Task.state, still inside its
    # transaction. Only offered when the task net-changed (§5B step 1).
    if task.state != old_task_state:
        stock_report_events = await sync_task_stock_assignments(
            ctx.session,
            [(task, old_task_state)],
            workspace_id=ctx.workspace_id,
            actor_user_id=ctx.user_id,
            now=now,
        )
        # Release fabric a now-finished task never got (needs_ordering/ordered ->
        # cancelled); same `changed` list and same command-level placement as the sync.
        upholstery_settle_events = await settle_finished_task_upholstery(
            ctx.session,
            [(task, old_task_state)],
            workspace_id=ctx.workspace_id,
            actor_user_id=ctx.user_id,
            now=now,
            username=ctx.identity.get("username"),
        )

    # 7. Realtime events, dispatched by the caller after commit.
    state_changed_items = [applied.step_changed_item]
    if applied.auto_paused_item is not None:
        state_changed_items.append(applied.auto_paused_item)
    pending_events: list = [
        BatchWorkspaceEvent(
            event_name="task:step-state-changed",
            workspace_id=ctx.workspace_id,
            items=state_changed_items,
        ),
    ]
    if task.state != old_task_state:
        pending_events.append(
            build_workspace_event(task, "task:state-changed", extra={"new_state": task.state.value})
        )
    for readiness_item in applied.readiness_changed_items:
        pending_events.append(
            WorkspaceEvent(
                event_name="task:step-readiness-changed",
                client_id=readiness_item["client_id"],
                workspace_id=ctx.workspace_id,
                extra={"new_readiness": readiness_item["new_readiness"]},
            )
        )
    pending_events.extend(applied.upholstery_events)
    pending_events.extend(stock_report_events)
    pending_events.extend(upholstery_settle_events)

    return StepStateTransitionResult(
        step=step,
        task=task,
        new_record=new_record,
        task_became_ready=applied.task_became_ready,
        pending_events=pending_events,
    )


async def transition_step_state(ctx: ServiceContext) -> dict:
    """CMD-12: the single-step transition endpoint (worker app / manager UI).

    A thin wrapper: parse, run `transition_step_state_in_session` in one transaction,
    dispatch its events after the commit, shape the response.
    """
    request = parse_transition_step_state_request(ctx.incoming_data)

    async with maybe_begin(ctx.session):
        result = await transition_step_state_in_session(
            ctx,
            task_id=request.task_id,
            step_id=request.step_id,
            new_state=request.new_state,
            pause_reason_id=request.pause_reason_id,
            description=request.description,
            credited_user_id=_resolve_transition_credit_user_id(ctx, request),
            mark_closing_record_inaccurate=request.mark_closing_record_inaccurate,
        )

    await event_bus.dispatch(result.pending_events)
    return {
        "step_id": result.step.client_id,
        "new_state": request.new_state.value,
        "last_state_record": serialize_step_state_record_light(result.new_record),
        # True only when completing this step was what finished the whole task
        # (last open step closed → task went READY). Not derived from sequence_order.
        "was_final_step": _completed_the_whole_task(result.task_became_ready, request.new_state),
        # The step's settled working seconds as of this commit, so a client can seed its
        # cache at onSuccess instead of waiting for a refetch. This is the settled column
        # only — it excludes any newly opened run, which accrues live on the client.
        "total_working_seconds": int(result.step.total_working_seconds or 0),
    }
