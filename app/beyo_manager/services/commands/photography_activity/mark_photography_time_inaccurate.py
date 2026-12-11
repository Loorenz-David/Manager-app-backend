"""POST /api/v1/photography/items/mark-time-inaccurate — contract v2 §7a.

Marks the Photography time Manager holds for an item as inaccurate after the fact (D18),
through `mark_step_time_inaccurate_in_session` — the same action a worker has in Manager's
own app (D15). Nothing is deleted; typical times drop the step and the item cost uses the
section typical instead. There is no unmark through the integration.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.services.commands.photography_activity._photography_step import (
    latest_completed_step_for_item,
    latest_working_record,
    no_photography_task,
    open_step_for_item,
    step_named_by_ref,
)
from beyo_manager.services.commands.photography_activity._request import (
    load_photographer_context,
    lock_worker,
)
from beyo_manager.services.commands.task_steps.mark_step_time_inaccurate import (
    mark_step_time_inaccurate_in_session,
)
from beyo_manager.services.commands.utils.transaction import maybe_begin
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.events import event_bus
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.items.resolve_item_ref import parse_item_ref, resolve_item_ref

logger = logging.getLogger(__name__)

RESULT_MARKED = "marked"
RESULT_ALREADY_MARKED = "already_marked"


class _MarkBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    workerId: str = Field(min_length=1, max_length=64)
    item: dict
    photographyRef: str | None = Field(default=None, max_length=64)


def parse_mark_body(raw: object) -> _MarkBody:
    if not isinstance(raw, dict):
        raise ValidationError("INVALID_REQUEST: the body must be a JSON object.")
    try:
        return _MarkBody.model_validate(raw)
    except PydanticValidationError as exc:
        fields = ", ".join(sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()}))
        raise ValidationError(f"INVALID_REQUEST: invalid or missing field(s): {fields}.") from exc


async def mark_photography_time_inaccurate(ctx: ServiceContext) -> dict:
    events: list = []
    async with maybe_begin(ctx.session):
        ctx = await authenticate_session_manager(ctx)
        body = parse_mark_body(ctx.incoming_data.get("body"))
        ref = parse_item_ref(body.item)
        photographer = await load_photographer_context(ctx, body.workerId)
        section = photographer.section
        locks = await lock_worker(ctx, body.workerId)

        item = await resolve_item_ref(ctx.session, ctx.workspace_id, ref)
        if item is None:
            raise NotFound("ITEM_NOT_FOUND: no live item matches this reference.")
        photography_ref = (body.photographyRef or "").strip() or None
        if photography_ref is not None:
            step = await step_named_by_ref(ctx.session, ctx.workspace_id, item.client_id, section.client_id, photography_ref)
        else:
            step = await open_step_for_item(
                ctx.session, ctx.workspace_id, item.client_id, section.client_id
            ) or await latest_completed_step_for_item(ctx.session, ctx.workspace_id, item.client_id, section.client_id)
        if step is None:
            raise no_photography_task()

        if step.recorded_time_marked_wrong:
            result = RESULT_ALREADY_MARKED
        else:
            record = await latest_working_record(ctx.session, ctx.workspace_id, step.client_id)
            if record is None:
                raise ConflictError("NO_RECORDED_TIME: the Photography step has never been worked on.")
            marked = await mark_step_time_inaccurate_in_session(photographer.ctx, record_id=record.client_id, now=locks.now)
            events.extend(marked.pending_events)
            result = RESULT_MARKED
        logger.info(
            "photography_activity.mark_time_inaccurate | workspace_id=%s worker_id=%s item_id=%s step_id=%s result=%s",
            ctx.workspace_id, body.workerId, item.client_id, step.client_id, result,
        )
        response = {"result": result, "itemId": item.client_id, "photographyRef": step.client_id}

    if events:
        await event_bus.dispatch(events)
    return response
