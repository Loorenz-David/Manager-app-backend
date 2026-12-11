"""Shared reads for the photographer-activity surface (`/api/v1/photography/*`)."""

from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.photography.section import PHOTOGRAPHY_SECTION_NAME
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ValidationError
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.models.tables.working_sections.working_section_membership import (
    WorkingSectionMembership,
)
from beyo_manager.models.tables.workspaces.workspace_membership import WorkspaceMembership

logger = logging.getLogger(__name__)


class PhotographySectionUnresolved(RuntimeError):
    """Not a DomainError on purpose: an operator misconfiguration renders as a plain 500,
    which Session Manager retries until the section is fixed (master plan B3 #3)."""


async def resolve_photography_section(session: AsyncSession, workspace_id: str) -> WorkingSection:
    """The workspace's one live working section named "photography" (trimmed, any case)."""
    sections = list(
        (
            await session.scalars(
                select(WorkingSection)
                .where(
                    WorkingSection.workspace_id == workspace_id,
                    WorkingSection.is_deleted.is_(False),
                    func.lower(func.trim(WorkingSection.name)) == PHOTOGRAPHY_SECTION_NAME,
                )
                .limit(2)
            )
        ).all()
    )
    if len(sections) != 1:
        logger.error(
            "photography section unresolved | workspace_id=%s found=%s",
            workspace_id,
            len(sections),
            extra={
                "event_type": "photography_section.unresolved",
                "workspace_id": workspace_id,
                "found": len(sections),
            },
        )
        raise PhotographySectionUnresolved(
            f"Expected exactly one live 'photography' section in {workspace_id}, found {len(sections)}."
        )
    return sections[0]


async def load_workspace_user(session: AsyncSession, workspace_id: str, worker_id: str) -> User:
    """The user behind `workerId`, if they belong to this workspace (active or not).
    Otherwise 404 `WORKER_NOT_FOUND`."""
    user = await session.scalar(
        select(User)
        .join(WorkspaceMembership, WorkspaceMembership.user_id == User.client_id)
        .where(
            User.client_id == worker_id,
            WorkspaceMembership.workspace_id == workspace_id,
        )
        .limit(1)
    )
    if user is None:
        raise NotFound(f"WORKER_NOT_FOUND: no worker {worker_id} in this workspace.")
    return user


async def is_current_photographer(
    session: AsyncSession, workspace_id: str, worker_id: str, photography_section_id: str
) -> bool:
    """An active workspace member with a live membership of the Photography section."""
    found = await session.scalar(
        select(WorkspaceMembership.user_id)
        .join(
            WorkingSectionMembership,
            (WorkingSectionMembership.user_id == WorkspaceMembership.user_id)
            & (WorkingSectionMembership.workspace_id == WorkspaceMembership.workspace_id),
        )
        .where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_id == worker_id,
            WorkspaceMembership.is_active.is_(True),
            WorkingSectionMembership.working_section_id == photography_section_id,
            WorkingSectionMembership.removed_at.is_(None),
        )
        .limit(1)
    )
    return found is not None


async def load_photographer(
    session: AsyncSession, workspace_id: str, worker_id: str, photography_section_id: str
) -> User:
    """§4.2: 404 `WORKER_NOT_FOUND`, or 422 `WORKER_NOT_PHOTOGRAPHER`, or the user."""
    user = await load_workspace_user(session, workspace_id, worker_id)
    if not await is_current_photographer(session, workspace_id, worker_id, photography_section_id):
        raise ValidationError(
            f"WORKER_NOT_PHOTOGRAPHER: {worker_id} is not an active member of the Photography section."
        )
    return user
