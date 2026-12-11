"""PHOTOGRAPHY_ACTIVITY_SWEEP: stop activities Session Manager went silent on (§6.5, D7).

Runs on the recurring scheduler. For every activity whose last heartbeat is older than the
expiry, stop it as of that heartbeat through `stop_lost_activity` — the same function a
late request uses, so the recorded time does not depend on when this runs. The cadence
only decides how long Manager still *shows* the photographer as working.

One transaction per worker (M1): a failure stops only that worker, and the activity row is
taken with `SKIP LOCKED`, so a sweep never waits behind (or deadlocks with) a request for
the same worker — that request re-checks the expiry itself under the same lock.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.models.database import get_db_session
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.services.commands.photography_activity._connection_lost import (
    LostActivityStop,
    heartbeat_expired,
    stop_lost_activity,
)
from beyo_manager.services.commands.photography_activity._request import lock_worker_time_records
from beyo_manager.services.commands.utils.transaction import maybe_begin
from beyo_manager.services.infra.events import event_bus
from beyo_manager.services.infra.events.worker_shift_realtime import (
    emit_steps_paused,
    emit_worker_shift_state,
)
from beyo_manager.services.queries.photography_activity._activity_state import HEARTBEAT_EXPIRY

logger = logging.getLogger(__name__)

BATCH_SIZE = 200


async def handle_photography_activity_sweep(raw: dict, task_id: str) -> None:
    del raw
    async for session in get_db_session():
        stopped, ended = await sweep_stale_photography_activities(session)
        logger.info(
            "photography_activity.sweep_completed | task_id=%s stopped=%d ended_without_stop=%d",
            task_id, stopped, ended,
        )


async def sweep_stale_photography_activities(session: AsyncSession, *, now: datetime | None = None) -> tuple[int, int]:
    """Sweep every expired activity. Returns (stopped, ended without a stop)."""
    async with maybe_begin(session):
        candidates = (
            await session.execute(
                select(PhotographyWorkerActivity.client_id)
                .where(
                    PhotographyWorkerActivity.kind.is_not(None),
                    PhotographyWorkerActivity.last_heartbeat_at <= (now or _wall_clock()) - HEARTBEAT_EXPIRY,
                )
                .order_by(PhotographyWorkerActivity.last_heartbeat_at)
                .limit(BATCH_SIZE)
            )
        ).scalars().all()

    stopped = ended = 0
    for activity_id in candidates:
        try:
            outcome = await sweep_one_activity(session, activity_id, now=now)
        except Exception:
            logger.exception("photography_activity.sweep_failed | activity_id=%s", activity_id)
            continue
        if outcome is None:
            continue
        if outcome.stopped:
            stopped += 1
        else:
            ended += 1
    return stopped, ended


async def sweep_one_activity(
    session: AsyncSession, activity_id: str, *, now: datetime | None = None
) -> LostActivityStop | None:
    """Stop one activity if it is still expired once locked; None when skipped."""
    async with maybe_begin(session):
        row = await session.scalar(
            select(PhotographyWorkerActivity)
            .where(PhotographyWorkerActivity.client_id == activity_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None  # a request holds it, and re-checks the expiry itself
        shift = await lock_worker_time_records(session, row.workspace_id, row.worker_id)
        # The clock is read once the locks are held (see `lock_worker`).
        now = max(now, _wall_clock()) if now is not None else _wall_clock()
        if not heartbeat_expired(row, now):
            return None  # a heartbeat or `set` arrived between the scan and the lock
        workspace_id, worker_id = row.workspace_id, row.worker_id
        outcome = await stop_lost_activity(session, row, shift, now)
        row.updated_at = now

    if outcome.events:
        await event_bus.dispatch(outcome.events)
    if outcome.shift_changed:
        await emit_worker_shift_state(session, workspace_id, worker_id)
        await emit_steps_paused(workspace_id, outcome.paused_step_ids)
    return outcome


def _wall_clock() -> datetime:
    return datetime.now(timezone.utc)
