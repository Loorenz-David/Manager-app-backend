"""GET /api/v1/photography/pause-reasons?workerId= — contract v2 §5.3."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.pause_reasons.eligibility import is_pause_reason_eligible
from beyo_manager.domain.pause_reasons.enums import PauseTypeEnum
from beyo_manager.errors.validation import ValidationError
from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.pause_reasons.eligibility import load_pause_reason_links
from beyo_manager.services.queries.photography_activity._common import (
    load_workspace_user,
    resolve_photography_section,
)


async def eligible_photography_pause_reasons(
    session: AsyncSession,
    workspace_id: str,
    photography_section_id: str,
    worker_id: str | None,
    *,
    pause_reason_id: str | None = None,
) -> list[PauseReason]:
    """Live PERSONAL pause reasons eligible in the Photography section, and for `worker_id`
    when given (otherwise per-worker restrictions are ignored). Eligibility is Manager's own
    rule (`is_pause_reason_eligible`), the one `declare_worker_state` enforces.

    The single definition of "a reason Session Manager may use": §5.3 lists exactly these,
    and a `non_task` activity accepts exactly these (`pause_reason_id` narrows to one).
    """
    statement = select(PauseReason).where(
        PauseReason.workspace_id == workspace_id,
        PauseReason.is_deleted.is_(False),
        PauseReason.pause_type == PauseTypeEnum.PERSONAL,
    )
    if pause_reason_id is not None:
        statement = statement.where(PauseReason.client_id == pause_reason_id)
    reasons = list((await session.scalars(statement.order_by(PauseReason.name, PauseReason.client_id))).all())
    user_links, section_links = await load_pause_reason_links(
        session, workspace_id=workspace_id, pause_reason_ids=[r.client_id for r in reasons]
    )
    return [
        reason
        for reason in reasons
        if is_pause_reason_eligible(
            linked_user_ids=user_links[reason.client_id] if worker_id is not None else set(),
            linked_working_section_ids=section_links[reason.client_id],
            target_user_ids={worker_id} if worker_id is not None else set(),
            target_working_section_ids={photography_section_id},
        )
    ]


async def list_photography_pause_reasons(ctx: ServiceContext) -> dict:
    """§5.3: the reasons Session Manager may configure for `non_task` time."""
    ctx = await authenticate_session_manager(ctx)
    worker_id = ctx.incoming_data.get("worker_id")
    if worker_id is not None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValidationError("INVALID_REQUEST: workerId must be a non-empty string.")
        worker_id = worker_id.strip()
        await load_workspace_user(ctx.session, ctx.workspace_id, worker_id)
    section = await resolve_photography_section(ctx.session, ctx.workspace_id)
    eligible = await eligible_photography_pause_reasons(ctx.session, ctx.workspace_id, section.client_id, worker_id)
    return {
        "pauseReasons": [
            {
                "pauseReasonId": reason.client_id,
                "name": reason.name,
                "requiresDescription": bool(reason.requires_description),
                "imageUrl": reason.image_url,
            }
            for reason in eligible
        ]
    }
