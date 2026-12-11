"""What every photographer-activity write does first: identify the photographer, then lock.

Shared by `set_worker_activity`, `complete_photography` and
`mark_photography_time_inaccurate`, so the three serialise identically for one worker.

Lock order (M1, `research/m1_lock_order.md`): the worker's activity row (created on first
use) → the worker's open shift → the worker's WORKING step rows (clock-out's own ordered
lock) → whatever the reused services touch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.services.commands.users._clock_worker_shift import (
    _load_open_working_step_rows,
    load_open_worker_shift_for_update,
)
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.photography_activity._common import (
    load_photographer,
    resolve_photography_section,
)

logger = logging.getLogger(__name__)


@dataclass
class Photographer:
    worker: User
    section: WorkingSection
    # Acts as the photographer: every write is theirs, never a shared service user's,
    # because Manager's one-active-step rule matches records by `ctx.user_id` (M1).
    ctx: ServiceContext


async def load_photographer_context(ctx: ServiceContext, worker_id: str) -> Photographer:
    """§4.2 checks (404 `WORKER_NOT_FOUND`, 422 `WORKER_NOT_PHOTOGRAPHER`) on an
    authenticated, workspace-scoped `ctx`."""
    section = await resolve_photography_section(ctx.session, ctx.workspace_id)
    worker = await load_photographer(ctx.session, ctx.workspace_id, worker_id, section.client_id)
    worker_ctx = replace(
        ctx,
        identity={"user_id": worker.client_id, "workspace_id": ctx.workspace_id, "username": worker.username},
        incoming_data={},
    )
    return Photographer(worker=worker, section=section, ctx=worker_ctx)


@dataclass
class WorkerLocks:
    row: PhotographyWorkerActivity
    shift: UserShiftStateRecord | None
    # The time this request records at: read after the locks are held.
    now: datetime


async def lock_worker(ctx: ServiceContext, worker_id: str) -> WorkerLocks:
    await ctx.session.execute(
        insert(PhotographyWorkerActivity)
        .values(workspace_id=ctx.workspace_id, worker_id=worker_id, created_at=ctx.now, updated_at=ctx.now)
        .on_conflict_do_nothing(constraint="uq_photography_worker_activities_worker")
    )
    row = (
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
    # Read the clock again now that the lock is held. `ctx.now` was stamped when the request
    # arrived; a request that waited behind another one for this worker would otherwise
    # close that one's records *before* they began (a check-constraint violation, measured
    # by the concurrency test). `max` keeps an explicit `now`.
    now = max(ctx.now, datetime.now(timezone.utc))
    shift = await lock_worker_time_records(ctx.session, ctx.workspace_id, worker_id)
    return WorkerLocks(row=row, shift=shift, now=now)


async def lock_worker_time_records(session: AsyncSession, workspace_id: str, worker_id: str) -> UserShiftStateRecord | None:
    """The rest of the M1 order once the activity row is held: the open shift, then the
    worker's WORKING step rows. Returns the open shift."""
    shift = await load_open_worker_shift_for_update(session, workspace_id, worker_id)
    await _load_open_working_step_rows(session, workspace_id, worker_id)
    return shift


def end_pointer(row: PhotographyWorkerActivity, reason: str, now: datetime) -> None:
    logger.info(
        "photography_activity.ended | workspace_id=%s worker_id=%s kind=%s step_id=%s reason=%s",
        row.workspace_id, row.worker_id, row.kind, row.step_id, reason,
    )
    clear_target(row)
    row.ended_at = now
    row.ended_reason = reason


def clear_target(row: PhotographyWorkerActivity) -> None:
    row.kind = None
    row.item_id = None
    row.item_ref_snapshot = None
    row.step_id = None
    row.declared_record_id = None
    row.pause_reason_id = None
    row.activated_at = None
