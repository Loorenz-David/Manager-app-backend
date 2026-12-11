"""The single-step transition after the 2026-12-11 reconciliation.

`transition_step_state` (the worker-app / manager endpoint) is now a thin wrapper over
`transition_step_state_in_session`, which runs the shared core `_apply_step_transition`.
These tests pin, at the service boundary:

- the inaccurate-time flag on the endpoint (previously unit-tested on a helper that no longer
  exists; the rule now lives in the core);
- the in-session contract other callers (the Session Manager integration) rely on: it
  dispatches nothing itself and hands the caller the realtime events, and it accepts an
  explicit `now` and a system `transition_reason`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum, TaskTypeEnum
from beyo_manager.domain.transitions.enums import TransitionReasonEnum
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.models.tables.workspaces.workspace import Workspace
from beyo_manager.services.commands.task_steps import transition_step_state as module
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state,
    transition_step_state_in_session,
)
from beyo_manager.services.context import ServiceContext

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _seed(db_session, *, task_state: TaskStateEnum = TaskStateEnum.WORKING):
    suffix = uuid4().hex[:8]
    workspace = Workspace(name=f"tssis-{suffix}")
    user = User(
        username=f"tssis-{suffix}",
        email=f"tssis-{suffix}@example.com",
        password="test-password-hash",
    )
    db_session.add_all([workspace, user])
    await db_session.flush()
    task = Task(
        workspace_id=workspace.client_id,
        task_scalar_id=int(suffix[:6], 16),
        task_type=TaskTypeEnum.INTERNAL,
        state=task_state,
        created_by_id=user.client_id,
    )
    section = WorkingSection(
        workspace_id=workspace.client_id,
        name=f"tssis-sec-{suffix}",
        created_by_id=user.client_id,
    )
    db_session.add_all([task, section])
    await db_session.flush()
    step = TaskStep(
        workspace_id=workspace.client_id,
        task_id=task.client_id,
        working_section_id=section.client_id,
        working_section_name_snapshot=section.name,
        state=TaskStepStateEnum.PENDING,
        assigned_worker_id=user.client_id,
        allows_batch_working=False,
        created_by_id=user.client_id,
    )
    db_session.add(step)
    await db_session.flush()
    return workspace, user, task, step


async def _open(db_session, workspace, user, step, state, entered_at) -> StepStateRecord:
    record = StepStateRecord(
        workspace_id=workspace.client_id,
        step_id=step.client_id,
        state=state,
        entered_at=entered_at,
        exited_at=None,
        created_by_id=user.client_id,
        credited_user_id=user.client_id,
    )
    db_session.add(record)
    await db_session.flush()
    step.state = state
    step.latest_state_record_id = record.client_id
    await db_session.flush()
    return record


def _ctx(db_session, workspace, user, incoming=None) -> ServiceContext:
    return ServiceContext(
        identity={
            "workspace_id": workspace.client_id,
            "user_id": user.client_id,
            "role_name": "worker",
            "username": "tssis-tester",
        },
        incoming_data=incoming or {},
        session=db_session,
    )


async def _records(db_session, step) -> list[StepStateRecord]:
    rows = await db_session.execute(
        select(StepStateRecord)
        .where(StepStateRecord.step_id == step.client_id)
        .order_by(StepStateRecord.entered_at, StepStateRecord.created_at)
    )
    return list(rows.scalars())


async def test_endpoint_completion_marked_inaccurate_flags_step_and_both_records(db_session):
    workspace, user, task, step = await _seed(db_session)
    now = datetime.now(timezone.utc)
    working = await _open(db_session, workspace, user, step, TaskStepStateEnum.WORKING, now - timedelta(seconds=600))

    await transition_step_state(_ctx(db_session, workspace, user, {
        "task_id": task.client_id,
        "step_id": step.client_id,
        "new_state": TaskStepStateEnum.COMPLETED.value,
        "mark_closing_record_inaccurate": True,
    }))

    await db_session.refresh(step)
    records = await _records(db_session, step)
    completed = [r for r in records if r.state == TaskStepStateEnum.COMPLETED]
    assert step.state == TaskStepStateEnum.COMPLETED
    assert step.recorded_time_marked_wrong is True
    assert [r.client_id for r in records if r.recorded_time_marked_wrong] == [
        working.client_id, completed[0].client_id,
    ]


async def test_endpoint_pause_marked_inaccurate_flags_only_the_closing_record(db_session):
    workspace, user, task, step = await _seed(db_session)
    now = datetime.now(timezone.utc)
    working = await _open(db_session, workspace, user, step, TaskStepStateEnum.WORKING, now - timedelta(seconds=600))

    await transition_step_state(_ctx(db_session, workspace, user, {
        "task_id": task.client_id,
        "step_id": step.client_id,
        "new_state": TaskStepStateEnum.PAUSED.value,
        "mark_closing_record_inaccurate": True,
    }))

    records = await _records(db_session, step)
    assert [r.client_id for r in records if r.recorded_time_marked_wrong] == [working.client_id]
    assert [r.state for r in records] == [TaskStepStateEnum.WORKING, TaskStepStateEnum.PAUSED]


async def test_endpoint_completion_without_flag_marks_nothing(db_session):
    workspace, user, task, step = await _seed(db_session)
    now = datetime.now(timezone.utc)
    await _open(db_session, workspace, user, step, TaskStepStateEnum.WORKING, now - timedelta(seconds=600))

    await transition_step_state(_ctx(db_session, workspace, user, {
        "task_id": task.client_id,
        "step_id": step.client_id,
        "new_state": TaskStepStateEnum.COMPLETED.value,
    }))

    await db_session.refresh(step)
    assert step.recorded_time_marked_wrong is False
    assert not [r for r in await _records(db_session, step) if r.recorded_time_marked_wrong]


async def test_in_session_dispatches_nothing_and_returns_the_events(db_session, monkeypatch):
    dispatched: list = []

    async def _spy(events):
        dispatched.append(events)

    monkeypatch.setattr(module.event_bus, "dispatch", _spy)
    workspace, user, task, step = await _seed(db_session)
    await _open(db_session, workspace, user, step, TaskStepStateEnum.PENDING, datetime.now(timezone.utc) - timedelta(seconds=60))

    result = await transition_step_state_in_session(
        _ctx(db_session, workspace, user),
        task_id=task.client_id,
        step_id=step.client_id,
        new_state=TaskStepStateEnum.WORKING,
    )

    assert dispatched == []
    names = [event.event_name for event in result.pending_events]
    assert names[0] == "task:step-state-changed"
    assert result.pending_events[0].items == [
        {"client_id": step.client_id, "new_state": TaskStepStateEnum.WORKING.value}
    ]
    assert result.step.state == TaskStepStateEnum.WORKING


async def test_in_session_honours_explicit_now_and_system_reason(db_session):
    workspace, user, task, step = await _seed(db_session)
    started = datetime.now(timezone.utc) - timedelta(seconds=900)
    working = await _open(db_session, workspace, user, step, TaskStepStateEnum.WORKING, started)
    paused_at = started + timedelta(seconds=300)

    result = await transition_step_state_in_session(
        _ctx(db_session, workspace, user),
        task_id=task.client_id,
        step_id=step.client_id,
        new_state=TaskStepStateEnum.PAUSED,
        transition_reason=TransitionReasonEnum.OTHER_TASK_PRIORITY.value,
        now=paused_at,
    )

    await db_session.refresh(working)
    assert working.exited_at == paused_at
    assert result.new_record.entered_at == paused_at
    assert result.new_record.transition_reason == TransitionReasonEnum.OTHER_TASK_PRIORITY.value
    assert result.new_record.pause_reason_id is None


async def test_in_session_refuses_an_illegal_transition_without_writing(db_session):
    workspace, user, task, step = await _seed(db_session)
    await _open(db_session, workspace, user, step, TaskStepStateEnum.PAUSED, datetime.now(timezone.utc) - timedelta(seconds=60))

    with pytest.raises(Exception) as refused:
        await transition_step_state_in_session(
            _ctx(db_session, workspace, user),
            task_id=task.client_id,
            step_id=step.client_id,
            new_state=TaskStepStateEnum.COMPLETED,
        )

    assert "Cannot transition step from paused to completed" in str(refused.value)
    assert [r.state for r in await _records(db_session, step)] == [TaskStepStateEnum.PAUSED]
