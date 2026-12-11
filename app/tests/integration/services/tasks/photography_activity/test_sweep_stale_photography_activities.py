"""Session Manager integration, stage 5: stopping activities Session Manager went silent on
(contract v2 §6.5, D7; M3 guards in `research/m3_backdated_closes.md`).

The sweeper and a late request share one stop, so both are tested here: time is cut at the
last heartbeat, the shift is reconciled at that same instant, and anything Manager changed
in the meantime is left alone.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from beyo_manager.domain.execution.enums import TaskType
from beyo_manager.domain.schedulers.enums import RecurringSchedulerTypeEnum, SchedulerStateEnum
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum
from beyo_manager.domain.users.enums import UserShiftStateEnum
from beyo_manager.domain.users.work_day import work_day_start
from beyo_manager.models.database import get_db_session
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.schedulers.recurring_scheduler import RecurringScheduler
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.services.commands.photography_activity import set_worker_activity as activity_module
from beyo_manager.services.commands.photography_activity.complete_photography import complete_photography
from beyo_manager.services.commands.photography_activity.set_worker_activity import set_worker_activity
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.commands.users.reconcile_worker_shift_state import (
    reconcile_worker_shift_state,
)
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.schedulers.recurring_scheduler_runner import RECURRING_TYPE_TO_TASK_TYPE
from beyo_manager.services.queries.photography_activity.get_worker_activity import get_worker_activity
from beyo_manager.services.tasks.photography_activity import sweep_stale_activities as sweep_module
from beyo_manager.services.tasks.photography_activity.sweep_stale_activities import (
    sweep_one_activity,
    sweep_stale_photography_activities,
)
from beyo_manager.workers.tasks_worker import HANDLER_MAP
from tests.fixtures.session_manager_world import (
    NOW,
    seed_item,
    seed_member,
    seed_open_shift,
    seed_pause_reason,
    seed_task,
    seed_world,
    sm_ctx,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

T1 = NOW + timedelta(minutes=1)
T2 = NOW + timedelta(minutes=2)
T3 = NOW + timedelta(minutes=3)
EXPIRED_AFTER_T2 = T2 + timedelta(minutes=5)


@pytest.fixture
def dispatched(monkeypatch) -> list[list]:
    calls: list[list] = []

    async def _record(events):
        calls.append(list(events))

    async def _shift_state(session, workspace_id, user_id):
        calls.append([("shift-state", user_id)])

    async def _steps_paused(workspace_id, step_ids):
        if step_ids:
            calls.append([("steps-paused", sorted(step_ids))])

    monkeypatch.setattr(activity_module.event_bus, "dispatch", _record)
    for module in (activity_module, sweep_module):
        monkeypatch.setattr(module, "emit_worker_shift_state", _shift_state)
        monkeypatch.setattr(module, "emit_steps_paused", _steps_paused)
    return calls


# --------------------------------------------------------------------------- helpers


class Client:
    def __init__(self, db_session, worker):
        self.db_session, self.worker, self.sequence = db_session, worker, 0

    async def send(self, activity, *, intent="set", now) -> dict:
        self.sequence += 1
        body = {"instanceId": "sm-a", "sequence": self.sequence, "intent": intent, "activity": activity}
        return await set_worker_activity(sm_ctx(self.db_session, now=now, worker_id=self.worker.client_id, body=body))

    async def heartbeat(self, activity, *, now) -> dict:
        return await self.send(activity, intent="heartbeat", now=now)


async def _setup(db_session, monkeypatch, *, shift=True):
    world = await seed_world(db_session, monkeypatch)
    worker = await seed_member(db_session, world, f"pho-{world.ws[-6:].lower()}", sections=[world.photography])
    if shift:
        await seed_open_shift(db_session, world, worker, started_at=NOW - timedelta(minutes=30))
    return world, worker


async def _photographing(db_session, world, worker, sku):
    """The photographer starts an item at T1 and heartbeats at T2; Manager's outbox has
    reconciled the shift to WORKING at T1, as it does for every step transition."""
    item = await seed_item(db_session, world, sku=sku, article_number=f"A-{sku}")
    await seed_task(db_session, world, item, TaskStateEnum.WORKING)
    client = Client(db_session, worker)
    started = await client.send(photo(item), now=T1)
    await reconcile_worker_shift_state(db_session, world.ws, worker.client_id, T1)
    await client.heartbeat(photo(item), now=T2)
    return client, item, started["activity"]["current"]["photographyRef"]


def photo(item) -> dict:
    return {"kind": "photography_task", "item": {"sku": item.sku}}


async def _row(db_session, worker) -> PhotographyWorkerActivity:
    return await db_session.scalar(
        select(PhotographyWorkerActivity)
        .where(PhotographyWorkerActivity.worker_id == worker.client_id)
        .execution_options(populate_existing=True)
    )


async def _sweep(db_session, worker, *, now=EXPIRED_AFTER_T2):
    return await sweep_one_activity(db_session, (await _row(db_session, worker)).client_id, now=now)


async def _working_records(db_session, step_id) -> list[tuple]:
    rows = (
        await db_session.execute(
            select(StepStateRecord.entered_at, StepStateRecord.exited_at, StepStateRecord.credited_user_id).where(
                StepStateRecord.step_id == step_id, StepStateRecord.state == TaskStepStateEnum.WORKING,
            )
        )
    ).all()
    return sorted(tuple(r) for r in rows)


async def _open_shift(db_session, worker) -> UserShiftStateRecord:
    return await db_session.scalar(
        select(UserShiftStateRecord)
        .where(UserShiftStateRecord.user_id == worker.client_id, UserShiftStateRecord.exited_at.is_(None))
        .execution_options(populate_existing=True)
    )


async def _step(db_session, step_id) -> TaskStep:
    return await db_session.scalar(
        select(TaskStep).where(TaskStep.client_id == step_id).execution_options(populate_existing=True)
    )


async def _manager_moves(db_session, world, step, new_state, *, credited, now):
    ctx = ServiceContext(
        identity={"user_id": world.admin.client_id, "workspace_id": world.ws}, incoming_data={}, session=db_session,
    )
    await transition_step_state_in_session(
        ctx, task_id=step.task_id, step_id=step.client_id, new_state=new_state, credited_user_id=credited, now=now,
    )


# --------------------------------------------------------------------------- sweeper: photography_task


async def test_a_silent_photography_activity_is_paused_as_of_the_last_heartbeat(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    _, _, step_id = await _photographing(db_session, world, worker, "SW-1")
    dispatched.clear()

    outcome = await _sweep(db_session, worker)

    assert outcome.stopped is True
    assert await _working_records(db_session, step_id) == [(T1, T2, worker.client_id)]
    paused = await db_session.scalar(
        select(StepStateRecord).where(StepStateRecord.step_id == step_id, StepStateRecord.exited_at.is_(None))
    )
    assert (paused.state, paused.entered_at, paused.credited_user_id, paused.transition_reason) == (
        TaskStepStateEnum.PAUSED, T2, worker.client_id, "session_connection_lost",
    )
    assert (await _step(db_session, step_id)).state == TaskStepStateEnum.PAUSED
    shift = await _open_shift(db_session, worker)
    assert (shift.entered_at, shift.state != UserShiftStateEnum.WORKING) == (T2, True)
    state = await get_worker_activity(sm_ctx(db_session, worker_id=worker.client_id))
    assert (state["activity"]["current"], state["activity"]["ended"]["reason"]) == (None, "connection_lost")
    assert state["activity"]["ended"]["at"].startswith(T2.isoformat()[:19])
    flat = [entry for call in dispatched for entry in call]
    assert ("shift-state", worker.client_id) in flat
    assert ("steps-paused", [step_id]) in flat


async def test_an_activity_still_within_its_expiry_is_left_running(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    _, _, step_id = await _photographing(db_session, world, worker, "SW-FRESH")

    outcome = await _sweep(db_session, worker, now=T2 + timedelta(minutes=2, seconds=59))

    assert outcome is None
    assert (await _step(db_session, step_id)).state == TaskStepStateEnum.WORKING
    assert (await _row(db_session, worker)).kind == "photography_task"


async def test_the_cut_is_clamped_to_a_shift_change_recorded_after_the_last_heartbeat(
    db_session, monkeypatch, dispatched
):
    """M3: a reconcile at the last heartbeat while a later shift row exists would violate the
    shift timeline; the cut moves to that row instead of writing before it."""
    world, worker = await _setup(db_session, monkeypatch)
    item = await seed_item(db_session, world, sku="SW-CLAMP")
    await seed_task(db_session, world, item, TaskStateEnum.WORKING)
    started = await Client(db_session, worker).send(photo(item), now=T1)
    step_id = started["activity"]["current"]["photographyRef"]
    # Manager's outbox reconciled late: the shift turned WORKING at T2, after the last
    # heartbeat (T1).
    await reconcile_worker_shift_state(db_session, world.ws, worker.client_id, T2)

    outcome = await _sweep(db_session, worker, now=T2 + timedelta(minutes=5))

    assert outcome.stopped is True
    assert await _working_records(db_session, step_id) == [(T1, T2, worker.client_id)]
    assert (await _open_shift(db_session, worker)).entered_at == T2


async def test_a_step_manager_changed_is_left_alone_and_the_pointer_says_so(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    _, _, step_id = await _photographing(db_session, world, worker, "SW-MGR")
    step = await _step(db_session, step_id)
    await _manager_moves(db_session, world, step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T3)
    before = await _working_records(db_session, step_id)

    outcome = await _sweep(db_session, worker)

    assert outcome.stopped is False
    assert await _working_records(db_session, step_id) == before == [(T1, T3, worker.client_id)]
    assert (await _row(db_session, worker)).ended_reason == "changed_in_manager"


async def test_work_restarted_in_manager_after_the_last_heartbeat_is_not_cut(db_session, monkeypatch, dispatched):
    """The step is WORKING and credited to the photographer again, but that run began after
    Session Manager went quiet: it was started in Manager, so the sweeper must not end it."""
    world, worker = await _setup(db_session, monkeypatch)
    _, _, step_id = await _photographing(db_session, world, worker, "SW-RESTART")
    step = await _step(db_session, step_id)
    await _manager_moves(db_session, world, step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T3)
    resumed_at = T3 + timedelta(minutes=1)
    await _manager_moves(db_session, world, step, TaskStepStateEnum.WORKING, credited=worker.client_id, now=resumed_at)

    outcome = await _sweep(db_session, worker, now=resumed_at + timedelta(minutes=1))

    assert outcome.stopped is False
    assert (await _step(db_session, step_id)).state == TaskStepStateEnum.WORKING
    assert await _working_records(db_session, step_id) == [(T1, T3, worker.client_id), (resumed_at, None, worker.client_id)]
    assert (await _row(db_session, worker)).ended_reason == "changed_in_manager"


# --------------------------------------------------------------------------- sweeper: non_task


async def test_a_silent_non_task_activity_closes_its_declaration_at_the_last_heartbeat_by_nobody(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Product photos")
    client = Client(db_session, worker)
    declared = await client.send({"kind": "non_task", "pauseReasonId": reason.client_id}, now=T1)
    await client.heartbeat({"kind": "non_task", "pauseReasonId": reason.client_id}, now=T2)
    assert declared["applied"] == "started"

    outcome = await _sweep(db_session, worker)

    assert outcome.stopped is True
    record = await db_session.scalar(
        select(UserDeclaredStateRecord)
        .where(UserDeclaredStateRecord.user_id == worker.client_id)
        .execution_options(populate_existing=True)
    )
    assert (record.entered_at, record.exited_at, record.closed_by_id) == (T1, T2, None)
    shift = await _open_shift(db_session, worker)
    assert (shift.entered_at, shift.state) == (T2, UserShiftStateEnum.IDLE)
    assert (await _row(db_session, worker)).ended_reason == "connection_lost"


# --------------------------------------------------------------------------- the scan


async def test_the_scan_stops_every_expired_worker_even_when_one_fails(db_session, monkeypatch, dispatched):
    world, first = await _setup(db_session, monkeypatch)
    second = await seed_member(db_session, world, f"two-{world.ws[-6:].lower()}", sections=[world.photography])
    await seed_open_shift(db_session, world, second, started_at=NOW - timedelta(minutes=30))
    _, _, first_step = await _photographing(db_session, world, first, "SW-A")
    _, _, second_step = await _photographing(db_session, world, second, "SW-B")
    first_id = first.client_id  # plain ids: the failed worker's rollback expires every ORM object
    await db_session.commit()
    real_stop = sweep_module.stop_lost_activity

    async def _failing_for_first(session, row, shift, now):
        if row.worker_id == first_id:
            raise RuntimeError("boom")
        return await real_stop(session, row, shift, now)

    monkeypatch.setattr(sweep_module, "stop_lost_activity", _failing_for_first)

    await sweep_stale_photography_activities(db_session, now=EXPIRED_AFTER_T2)

    assert (await _step(db_session, first_step)).state == TaskStepStateEnum.WORKING
    assert (await _step(db_session, second_step)).state == TaskStepStateEnum.PAUSED
    first_row = await db_session.scalar(
        select(PhotographyWorkerActivity).where(PhotographyWorkerActivity.worker_id == first_id)
    )
    assert first_row.kind == "photography_task"


async def test_a_row_held_by_a_request_is_skipped_not_waited_for(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    _, _, step_id = await _photographing(db_session, world, worker, "SW-LOCK")
    await db_session.commit()
    row_id = (await _row(db_session, worker)).client_id
    held, release = asyncio.Event(), asyncio.Event()

    async def _request_holding_the_row():
        async for session in get_db_session():
            await session.execute(
                select(PhotographyWorkerActivity).where(PhotographyWorkerActivity.client_id == row_id).with_for_update()
            )
            held.set()
            await asyncio.wait_for(release.wait(), timeout=10)
            await session.commit()
            return

    holder = asyncio.create_task(_request_holding_the_row())
    await asyncio.wait_for(held.wait(), timeout=5)
    try:
        async for session in get_db_session():
            outcome = await asyncio.wait_for(sweep_one_activity(session, row_id, now=EXPIRED_AFTER_T2), timeout=3)
            break
    finally:
        release.set()
        await asyncio.wait_for(holder, timeout=10)

    assert outcome is None
    assert (await _step(db_session, step_id)).state == TaskStepStateEnum.WORKING


# --------------------------------------------------------------------------- late requests


async def test_a_late_heartbeat_gets_connection_lost_and_the_gap_is_not_booked(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    client, item, step_id = await _photographing(db_session, world, worker, "SW-LATE")
    late = T2 + timedelta(minutes=4)

    beat = await client.heartbeat(photo(item), now=late)
    restarted = await client.send(photo(item), now=late)

    assert (beat["applied"], beat["activity"]["ended"]["reason"]) == ("ended", "connection_lost")
    assert restarted["applied"] == "resumed"
    assert await _working_records(db_session, step_id) == [
        (T1, T2, worker.client_id), (late, None, worker.client_id),
    ]


async def test_a_late_switch_to_non_task_cuts_the_gap_then_declares_on_the_current_shift(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Product photos")
    client, _, step_id = await _photographing(db_session, world, worker, "SW-SWITCH")
    late = T2 + timedelta(minutes=4)

    switched = await client.send({"kind": "non_task", "pauseReasonId": reason.client_id}, now=late)

    assert switched["applied"] == "started"
    assert await _working_records(db_session, step_id) == [(T1, T2, worker.client_id)]
    declared = await db_session.scalar(
        select(UserDeclaredStateRecord)
        .where(UserDeclaredStateRecord.user_id == worker.client_id, UserDeclaredStateRecord.exited_at.is_(None))
        .execution_options(populate_existing=True)
    )
    assert declared.entered_at == late
    shift = await _open_shift(db_session, worker)
    assert (shift.state, shift.entered_at) == (UserShiftStateEnum.IN_PAUSE, late)
    timeline = (
        await db_session.execute(
            select(UserShiftStateRecord.state, UserShiftStateRecord.entered_at, UserShiftStateRecord.exited_at)
            .where(
                UserShiftStateRecord.user_id == worker.client_id,
                UserShiftStateRecord.state != UserShiftStateEnum.STARTED_SHIFT,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    assert sorted((r.entered_at, r.state.value, r.exited_at) for r in timeline if r.entered_at >= T1) == [
        (T1, "working", T2), (T2, "in_pause", late), (late, "in_pause", None),
    ]


async def test_a_late_set_after_midnight_cuts_the_gap_then_starts_the_new_day(db_session, monkeypatch, dispatched):
    """Started 23:56, last heartbeat 23:58, next request 00:05: the gap is cut at 23:58, yesterday's shift
    ends at midnight, and the new work is declared on a shift that starts at 00:05."""
    # The coming midnight: requests record at no earlier than the wall clock (`lock_worker`).
    midnight = work_day_start(NOW) + timedelta(days=1)
    started, last_beat, late = midnight - timedelta(minutes=4), midnight - timedelta(minutes=2), midnight + timedelta(minutes=5)
    world, worker = await _setup(db_session, monkeypatch, shift=False)
    await seed_open_shift(db_session, world, worker, started_at=midnight - timedelta(hours=1))
    reason = await seed_pause_reason(db_session, world, "Product photos")
    item = await seed_item(db_session, world, sku="SW-MID")
    await seed_task(db_session, world, item, TaskStateEnum.WORKING)
    client = Client(db_session, worker)
    step_id = (await client.send(photo(item), now=started))["activity"]["current"]["photographyRef"]
    await reconcile_worker_shift_state(db_session, world.ws, worker.client_id, started)
    await client.heartbeat(photo(item), now=last_beat)

    switched = await client.send({"kind": "non_task", "pauseReasonId": reason.client_id}, now=late)

    assert switched["applied"] == "started"
    assert await _working_records(db_session, step_id) == [(started, last_beat, worker.client_id)]
    ended = await db_session.scalar(
        select(UserShiftStateRecord.entered_at).where(
            UserShiftStateRecord.user_id == worker.client_id,
            UserShiftStateRecord.state == UserShiftStateEnum.ENDED_SHIFT,
        )
    )
    assert ended == midnight
    shift = await _open_shift(db_session, worker)
    assert (shift.state, shift.entered_at) == (UserShiftStateEnum.IN_PAUSE, late)


async def test_a_late_complete_books_no_time_for_the_silent_gap(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    _, item, step_id = await _photographing(db_session, world, worker, "SW-CMP")
    late = T2 + timedelta(minutes=10)

    result = await complete_photography(
        sm_ctx(db_session, now=late, body={"workerId": worker.client_id, "item": {"sku": item.sku}})
    )

    assert result["result"] == "completed"
    assert await _working_records(db_session, step_id) == [
        (T1, T2, worker.client_id), (late, late, worker.client_id),
    ]


# --------------------------------------------------------------------------- wiring


async def test_the_sweeper_is_scheduled_every_minute_and_handled(db_session):
    scheduler = await db_session.scalar(
        select(RecurringScheduler).where(
            RecurringScheduler.type == RecurringSchedulerTypeEnum.PHOTOGRAPHY_ACTIVITY_SWEEP
        )
    )
    assert scheduler is not None, "the migration seeds the recurring scheduler row"
    assert (scheduler.state, scheduler.interval, scheduler.interval_value.value) == (
        SchedulerStateEnum.ACTIVE, 1, "minutes",
    )
    task_type = RECURRING_TYPE_TO_TASK_TYPE[RecurringSchedulerTypeEnum.PHOTOGRAPHY_ACTIVITY_SWEEP]
    assert task_type == TaskType.PHOTOGRAPHY_ACTIVITY_SWEEP
    assert HANDLER_MAP[task_type] is sweep_module.handle_photography_activity_sweep
