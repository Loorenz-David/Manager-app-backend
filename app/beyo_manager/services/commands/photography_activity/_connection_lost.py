"""Stopping an activity Session Manager stopped hearing about (contract v2 §6.5, D7, M3).

"If Manager hears nothing for 3 minutes, it stops the activity as of the last heartbeat."
One implementation, called by the sweeper (`services/tasks/photography_activity/`) and by
every write that finds the pointer already past its expiry, so the outcome does not depend
on when the sweeper happens to run: a heartbeat arriving after a 4-minute gap gets
`ended: connection_lost` instead of silently booking the gap.

Time is cut at the last heartbeat, through the same services a worker's own pause or
declared-state close uses (D15), with the M3 guards
(`research/m3_backdated_closes.md`):

- the caller holds the M1 locks (activity row → shift → WORKING step rows);
- Manager must still record exactly what the pointer names, and that record must have
  begun no later than the last heartbeat. Otherwise something in Manager changed it, the
  pointer ends `changed_in_manager`, and Manager's records stand;
- the cut is clamped to `max(last heartbeat, the record's start, the open shift row's
  start)`, so nothing is written before something already recorded;
- the shift is reconciled at that same instant, so the shift timeline is exact too.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.transitions.enums import TransitionReasonEnum
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.services.commands.photography_activity._request import end_pointer
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.commands.users.close_declared_worker_state import _close_open_declaration
from beyo_manager.services.commands.users.reconcile_worker_shift_state import (
    reconcile_worker_shift_state,
)
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.photography_activity._activity_state import (
    ENDED_CHANGED_IN_MANAGER,
    ENDED_CONNECTION_LOST,
    HEARTBEAT_EXPIRY,
    KIND_PHOTOGRAPHY_TASK,
    is_still_recording,
)

logger = logging.getLogger(__name__)

CONNECTION_LOST_DESCRIPTION = "Session Manager connection lost"


@dataclass
class LostActivityStop:
    """What a stop changed, for the caller to broadcast after its commit."""

    stopped: bool = False
    events: list = field(default_factory=list)
    paused_step_ids: list[str] = field(default_factory=list)
    shift_changed: bool = False


def heartbeat_expired(row: PhotographyWorkerActivity, now: datetime) -> bool:
    return row.kind is not None and row.last_heartbeat_at is not None and row.last_heartbeat_at + HEARTBEAT_EXPIRY <= now


async def stop_lost_activity(
    session: AsyncSession,
    row: PhotographyWorkerActivity,
    shift: UserShiftStateRecord | None,
    now: datetime,
) -> LostActivityStop:
    """Stop the expired activity `row` names as of its last heartbeat (M1 locks held)."""
    effects = LostActivityStop()
    lost_at = row.last_heartbeat_at
    if not await is_still_recording(session, row):
        end_pointer(row, ENDED_CHANGED_IN_MANAGER, now)
        return effects

    worker_ctx = await _worker_ctx(session, row)
    if row.kind == KIND_PHOTOGRAPHY_TASK:
        record = await session.scalar(
            select(StepStateRecord)
            .where(
                StepStateRecord.workspace_id == row.workspace_id,
                StepStateRecord.step_id == row.step_id,
                StepStateRecord.exited_at.is_(None),
                StepStateRecord.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if record.entered_at > lost_at:
            # Restarted after Session Manager went quiet: that was done in Manager.
            end_pointer(row, ENDED_CHANGED_IN_MANAGER, now)
            return effects
        cut_at = _clamp(lost_at, record.entered_at, shift)
        step = await session.get(TaskStep, row.step_id)
        paused = await transition_step_state_in_session(
            worker_ctx,
            task_id=step.task_id,
            step_id=step.client_id,
            new_state=TaskStepStateEnum.PAUSED,
            description=CONNECTION_LOST_DESCRIPTION,
            transition_reason=TransitionReasonEnum.SESSION_CONNECTION_LOST.value,
            now=cut_at,
        )
        effects.events.extend(paused.pending_events)
        reconciled = await reconcile_worker_shift_state(session, row.workspace_id, row.worker_id, cut_at)
        effects.paused_step_ids.extend([step.client_id, *reconciled.paused_step_ids])
    else:
        # The integration opened this declaration in a `set`, which stamped the heartbeat at
        # the same instant, so it never began after the last heartbeat.
        declared = await session.get(UserDeclaredStateRecord, row.declared_record_id)
        cut_at = _clamp(lost_at, declared.entered_at, shift)
        await _close_open_declaration(worker_ctx, row.worker_id, cut_at, by_system=True)

    effects.stopped = True
    effects.shift_changed = True
    logger.info(
        "photography_activity.connection_lost | workspace_id=%s worker_id=%s kind=%s step_id=%s "
        "last_heartbeat_at=%s cut_at=%s observed_at=%s",
        row.workspace_id, row.worker_id, row.kind, row.step_id, lost_at.isoformat(), cut_at.isoformat(), now.isoformat(),
    )
    end_pointer(row, ENDED_CONNECTION_LOST, cut_at)
    return effects


def _clamp(lost_at: datetime, record_started_at: datetime, shift: UserShiftStateRecord | None) -> datetime:
    candidates = [lost_at, record_started_at]
    if shift is not None:
        candidates.append(shift.entered_at)
    return max(candidates)


async def _worker_ctx(session: AsyncSession, row: PhotographyWorkerActivity) -> ServiceContext:
    """The photographer as actor: the pause is theirs, as every integration write is (M1)."""
    worker = await session.get(User, row.worker_id)
    return ServiceContext(
        identity={"user_id": row.worker_id, "workspace_id": row.workspace_id, "username": worker.username},
        incoming_data={},
        session=session,
    )
