"""GET /api/v1/photography/workers — contract v2 §5.2."""

from __future__ import annotations

from sqlalchemy import select

from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.working_sections.working_section_membership import (
    WorkingSectionMembership,
)
from beyo_manager.models.tables.workspaces.workspace_membership import WorkspaceMembership
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager
from beyo_manager.services.queries.photography_activity._common import resolve_photography_section


async def list_photographers(ctx: ServiceContext) -> dict:
    """Active workspace members currently in the Photography section, by username."""
    ctx = await authenticate_session_manager(ctx)
    section = await resolve_photography_section(ctx.session, ctx.workspace_id)
    rows = (
        await ctx.session.execute(
            select(User.client_id, User.username)
            .join(WorkspaceMembership, WorkspaceMembership.user_id == User.client_id)
            .join(
                WorkingSectionMembership,
                (WorkingSectionMembership.user_id == User.client_id)
                & (WorkingSectionMembership.workspace_id == WorkspaceMembership.workspace_id),
            )
            .where(
                WorkspaceMembership.workspace_id == ctx.workspace_id,
                WorkspaceMembership.is_active.is_(True),
                WorkingSectionMembership.working_section_id == section.client_id,
                WorkingSectionMembership.removed_at.is_(None),
            )
            .distinct()
            .order_by(User.username, User.client_id)
        )
    ).all()
    return {"workers": [{"workerId": user_id, "username": username} for user_id, username in rows]}
