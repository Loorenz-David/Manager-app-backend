"""GET /api/v1/photography/workers/{workerId}/activity — contract v2 §6.7.

A pure read with no ownership check, for Session Manager's startup and support views.
`current` is what Manager records *now*, so a pointer whose step was stopped in Manager
renders as ended (`changed_in_manager`) even before a heartbeat has noticed it.
"""

from __future__ import annotations

from beyo_manager.models.tables.items.item import Item
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.photography_activity._activity_state import (
    is_still_recording,
    load_activity_row,
    serialize_activity_state,
)
from beyo_manager.services.queries.photography_activity._common import load_workspace_user


async def get_worker_activity(ctx: ServiceContext) -> dict:
    ctx = await authenticate_session_manager(ctx)
    worker_id = ctx.incoming_data.get("worker_id") or ""
    await load_workspace_user(ctx.session, ctx.workspace_id, worker_id)

    row = await load_activity_row(ctx.session, ctx.workspace_id, worker_id)
    recording = row is not None and await is_still_recording(ctx.session, row)
    item = await ctx.session.get(Item, row.item_id) if row is not None and row.item_id else None
    return {
        "activity": serialize_activity_state(
            worker_id, row, item=item, recording=recording, observed_at=ctx.now
        )
    }
