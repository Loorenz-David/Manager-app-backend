"""Seeding for the Session Manager integration tests (contract v2).

Each call builds its own workspace, so every test is workspace-scoped and asserts only on
rows it created. `seed_world` also points the integration's key and workspace settings at
that workspace (through `monkeypatch`, so they are restored after the test).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from beyo_manager.config import settings
from beyo_manager.domain.pause_reasons.enums import PauseTypeEnum
from beyo_manager.domain.roles.enums import RoleNameEnum
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskItemRoleEnum, TaskStateEnum, TaskTypeEnum
from beyo_manager.domain.users.enums import UserShiftStateEnum
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
from beyo_manager.models.tables.roles.workspace_role import WorkspaceRole
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.models.tables.working_sections.working_section_membership import (
    WorkingSectionMembership,
)
from beyo_manager.models.tables.workspaces.workspace import Workspace
from beyo_manager.models.tables.workspaces.workspace_membership import WorkspaceMembership
from beyo_manager.services.context import ServiceContext
from tests.fixtures.phase2_row_factories import adopt_or_create_role

KEY = "sm-test-key"
NOW = datetime.now(timezone.utc)


@dataclass
class World:
    workspace: Workspace
    admin: User
    photography: WorkingSection | None
    other_section: WorkingSection

    @property
    def ws(self) -> str:
        return self.workspace.client_id


async def seed_world(db_session, monkeypatch, *, with_photography: bool = True) -> World:
    suffix = uuid4().hex[:8]
    admin = User(username=f"adm-{suffix}", email=f"adm-{suffix}@example.com", password="x")
    workspace = Workspace(name=f"sm-{suffix}")
    db_session.add_all([admin, workspace])
    await db_session.flush()
    photography = None
    if with_photography:
        photography = WorkingSection(
            workspace_id=workspace.client_id, name=" Photography ", created_by_id=admin.client_id
        )
        db_session.add(photography)
    other = WorkingSection(workspace_id=workspace.client_id, name="restoration", created_by_id=admin.client_id)
    db_session.add(other)
    await db_session.flush()
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", KEY)
    monkeypatch.setattr(settings, "session_manager_workspace_id", workspace.client_id)
    return World(workspace, admin, photography, other)


async def seed_member(db_session, world: World, username: str, *, active=True, sections=(), removed_sections=()) -> User:
    user = User(username=username, email=f"{username}-{uuid4().hex[:6]}@example.com", password="x")
    db_session.add(user)
    await db_session.flush()
    role = await adopt_or_create_role(db_session, RoleNameEnum.WORKER)
    workspace_role = WorkspaceRole(workspace_id=world.ws, role_id=role.client_id)
    db_session.add(workspace_role)
    await db_session.flush()
    db_session.add(
        WorkspaceMembership(
            user_id=user.client_id, workspace_id=world.ws,
            workspace_role_id=workspace_role.client_id, is_active=active,
        )
    )
    for section in sections:
        db_session.add(WorkingSectionMembership(
            workspace_id=world.ws, working_section_id=section.client_id, user_id=user.client_id,
            assigned_at=NOW, assigned_by_id=world.admin.client_id,
        ))
    for section in removed_sections:
        db_session.add(WorkingSectionMembership(
            workspace_id=world.ws, working_section_id=section.client_id, user_id=user.client_id,
            assigned_at=NOW - timedelta(days=2), assigned_by_id=world.admin.client_id,
            removed_at=NOW - timedelta(days=1), removed_by_id=world.admin.client_id,
        ))
    await db_session.flush()
    return user


async def seed_item(db_session, world: World, *, sku=None, article_number=None, deleted=False, **extra) -> Item:
    item = Item(workspace_id=world.ws, sku=sku, article_number=article_number, is_deleted=deleted, **extra)
    db_session.add(item)
    await db_session.flush()
    return item


async def seed_task(db_session, world: World, item: Item, state: TaskStateEnum, *, created_at=None) -> Task:
    task = Task(
        workspace_id=world.ws,
        task_scalar_id=int(uuid4().hex[:7], 16),
        task_type=TaskTypeEnum.INTERNAL,
        state=state,
        created_by_id=world.admin.client_id,
    )
    if created_at is not None:
        task.created_at = created_at
    db_session.add(task)
    await db_session.flush()
    db_session.add(TaskItem(
        workspace_id=world.ws, task_id=task.client_id, item_id=item.client_id,
        role=TaskItemRoleEnum.PRIMARY, created_by_id=world.admin.client_id,
    ))
    await db_session.flush()
    return task


async def seed_step(
    db_session,
    world: World,
    task: Task,
    section: WorkingSection,
    state: TaskStepStateEnum,
    *,
    worker: User | None = None,
    entered_at: datetime | None = None,
    allows_batch_working: bool = False,
) -> TaskStep:
    """A step in `state` with its open state record, as Manager's own writers leave it.
    `worker` is the assignee and the credited user of the open record."""
    actor = worker or world.admin
    step = TaskStep(
        workspace_id=world.ws, task_id=task.client_id, working_section_id=section.client_id,
        working_section_name_snapshot=section.name, state=state, created_by_id=world.admin.client_id,
        assigned_worker_id=worker.client_id if worker is not None else None,
        allows_batch_working=allows_batch_working,
    )
    db_session.add(step)
    await db_session.flush()
    if state not in (TaskStepStateEnum.COMPLETED, TaskStepStateEnum.SKIPPED):
        record = StepStateRecord(
            workspace_id=world.ws, step_id=step.client_id, state=state,
            entered_at=entered_at or NOW - timedelta(hours=1), exited_at=None,
            created_by_id=actor.client_id, credited_user_id=actor.client_id,
        )
        db_session.add(record)
        await db_session.flush()
        step.latest_state_record_id = record.client_id
        await db_session.flush()
    return step


def sm_ctx(db_session, key: str | None = KEY, *, now: datetime | None = None, **incoming) -> ServiceContext:
    """A Session Manager request: the key header plus the router's incoming keys."""
    headers = {} if key is None else {"x-api-key": key}
    ctx = ServiceContext(identity={}, incoming_data={"headers": headers, **incoming}, session=db_session)
    return replace(ctx, now=now) if now is not None else ctx


async def seed_pause_reason(
    db_session,
    world: World,
    name: str,
    *,
    pause_type: PauseTypeEnum = PauseTypeEnum.PERSONAL,
    requires_description: bool = False,
    deleted: bool = False,
) -> PauseReason:
    reason = PauseReason(
        workspace_id=world.ws, name=name, pause_type=pause_type, requires_description=requires_description,
        is_deleted=deleted, created_by_id=world.admin.client_id,
    )
    db_session.add(reason)
    await db_session.flush()
    return reason


async def seed_open_shift(db_session, world: World, worker: User, *, started_at: datetime) -> UserShiftStateRecord:
    """A clocked-in worker: the STARTED_SHIFT marker plus an open IDLE record."""
    db_session.add(UserShiftStateRecord(
        workspace_id=world.ws, user_id=worker.client_id, state=UserShiftStateEnum.STARTED_SHIFT,
        entered_at=started_at, exited_at=started_at, changed_by_id=worker.client_id,
    ))
    shift = UserShiftStateRecord(
        workspace_id=world.ws, user_id=worker.client_id, state=UserShiftStateEnum.IDLE,
        entered_at=started_at, exited_at=None, changed_by_id=worker.client_id,
    )
    db_session.add(shift)
    await db_session.flush()
    return shift
