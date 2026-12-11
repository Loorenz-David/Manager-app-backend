"""The analytics step-transition handler takes the worker's shift lock BEFORE it writes the step.

Cross-command lock order: shift row -> declared row -> step rows -> task. Clock-out, Connecteam,
auto clock-out and declare_worker_state hold the worker's shift row and then lock that worker's
step rows. Until 2026-12-11 this handler wrote the step's time totals first and took the shift
lock only at its closing reconcile — the reverse order, so the two could deadlock (Session
Manager integration, mechanism inventory M1, PE-1).

The order is forced by a **referee** session holding the shift row's `FOR UPDATE` (precedent:
`test_two_writers_on_one_assignment.py`). While the referee holds it, the handler must not hold
the step row: a third session's `FOR UPDATE NOWAIT` on the step has to succeed. With the old
order the handler has already updated the step and the probe fails with LockNotAvailable.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from beyo_manager.domain.execution.payloads.step_transition import StepTransitionPayload
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum, TaskTypeEnum
from beyo_manager.domain.users.enums import UserShiftStateEnum
from beyo_manager.models.database import get_db_session
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.models.tables.workspaces.workspace import Workspace
from beyo_manager.services.tasks.analytics.process_step_transition import (
    handle_process_step_transition,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _seed_committed(db_session):
    """A worker on an open shift whose step just went WORKING -> PAUSED (committed)."""
    suffix = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    workspace = Workspace(name=f"pe1-{suffix}")
    user = User(username=f"pe1-{suffix}", email=f"pe1-{suffix}@example.com", password="x")
    db_session.add_all([workspace, user])
    await db_session.flush()
    task = Task(
        workspace_id=workspace.client_id,
        task_scalar_id=int(suffix[:6], 16),
        task_type=TaskTypeEnum.INTERNAL,
        state=TaskStateEnum.WORKING,
        created_by_id=user.client_id,
    )
    section = WorkingSection(
        workspace_id=workspace.client_id, name=f"pe1-sec-{suffix}", created_by_id=user.client_id
    )
    db_session.add_all([task, section])
    await db_session.flush()
    step = TaskStep(
        workspace_id=workspace.client_id,
        task_id=task.client_id,
        working_section_id=section.client_id,
        working_section_name_snapshot=section.name,
        state=TaskStepStateEnum.PAUSED,
        assigned_worker_id=user.client_id,
        allows_batch_working=False,
        created_by_id=user.client_id,
    )
    db_session.add(step)
    await db_session.flush()
    working = StepStateRecord(
        workspace_id=workspace.client_id,
        step_id=step.client_id,
        state=TaskStepStateEnum.WORKING,
        entered_at=now - timedelta(seconds=600),
        exited_at=now - timedelta(seconds=60),
        created_by_id=user.client_id,
        credited_user_id=user.client_id,
    )
    paused = StepStateRecord(
        workspace_id=workspace.client_id,
        step_id=step.client_id,
        state=TaskStepStateEnum.PAUSED,
        entered_at=now - timedelta(seconds=60),
        exited_at=None,
        created_by_id=user.client_id,
        credited_user_id=user.client_id,
    )
    shift_started_at = now - timedelta(seconds=900)
    started_marker = UserShiftStateRecord(
        workspace_id=workspace.client_id,
        user_id=user.client_id,
        state=UserShiftStateEnum.STARTED_SHIFT,
        entered_at=shift_started_at,
        exited_at=shift_started_at,
    )
    shift = UserShiftStateRecord(
        workspace_id=workspace.client_id,
        user_id=user.client_id,
        state=UserShiftStateEnum.WORKING,
        entered_at=shift_started_at,
        exited_at=None,
    )
    db_session.add_all([working, paused, started_marker, shift])
    await db_session.flush()
    step.latest_state_record_id = paused.client_id
    await db_session.commit()
    payload = asdict(
        StepTransitionPayload(
            step_id=step.client_id,
            task_id=task.client_id,
            workspace_id=workspace.client_id,
            closing_record_id=working.client_id,
            closing_state=TaskStepStateEnum.WORKING.value,
            new_state=TaskStepStateEnum.PAUSED.value,
            performed_by_user_id=user.client_id,
            credited_user_id=user.client_id,
            assigned_worker_id=user.client_id,
            working_section_id=section.client_id,
            working_section_name_snapshot=section.name,
            entered_at=working.entered_at.isoformat(),
            exited_at=working.exited_at.isoformat(),
            step_task_id=task.client_id,
            closing_record_marked_wrong=False,
        )
    )
    return step.client_id, shift.client_id, payload


async def test_handler_waits_for_the_shift_lock_before_touching_the_step(db_session):
    step_id, shift_id, payload = await _seed_committed(db_session)
    held = asyncio.Event()
    release = asyncio.Event()

    async def _referee():
        async for session in get_db_session():
            await session.execute(
                select(UserShiftStateRecord)
                .where(UserShiftStateRecord.client_id == shift_id)
                .with_for_update()
            )
            held.set()
            await asyncio.wait_for(release.wait(), timeout=10)
            await session.commit()
            return
        raise AssertionError("referee session generator yielded no session")

    referee = asyncio.create_task(_referee())
    await asyncio.wait_for(held.wait(), timeout=5)
    handler = asyncio.create_task(handle_process_step_transition(payload, f"exec_pe1_{step_id}"))
    try:
        # The handler is now blocked somewhere behind the referee's shift lock.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(handler), timeout=0.75)

        probe_locked_the_step = False
        async for probe in get_db_session():
            locked = await probe.execute(
                select(TaskStep.client_id)
                .where(TaskStep.client_id == step_id)
                .with_for_update(nowait=True)
            )
            probe_locked_the_step = locked.scalar_one() == step_id
            await probe.rollback()
            break
        assert probe_locked_the_step, "the handler held the step row while waiting for the shift"
    finally:
        release.set()
        await asyncio.wait_for(referee, timeout=10)
        await asyncio.wait_for(handler, timeout=15)

    settled = None
    async for check in get_db_session():
        settled = await check.scalar(
            select(TaskStep.total_working_seconds).where(TaskStep.client_id == step_id)
        )
        break
    assert settled == 540
