"""Session Manager integration, stage 2: `PUT`/`GET /photography/workers/{workerId}/activity`
for `photography_task` and `null`.

Contract: docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md §6.
Master plan B4/B5, D1–D3 and the scenario table. Each test asserts outcomes at the service
boundary: the response, and the step / record / task state Manager ends up recording.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from beyo_manager.domain.pause_reasons.enums import PauseTypeEnum
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum
from beyo_manager.domain.transitions.enums import TransitionReasonEnum
from beyo_manager.domain.users.enums import UserShiftStateEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.permissions import SessionManagerAuthError
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.database import get_db_session
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
from beyo_manager.models.tables.pause_reasons.pause_reason_user_link import PauseReasonUserLink
from beyo_manager.models.tables.pause_reasons.pause_reason_working_section_link import (
    PauseReasonWorkingSectionLink,
)
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
from beyo_manager.models.tables.users.user_shift_state_record import UserShiftStateRecord
from beyo_manager.services.commands.photography_activity import set_worker_activity as module
from beyo_manager.services.commands.photography_activity.set_worker_activity import set_worker_activity
from beyo_manager.services.commands.task_steps.transition_step_state import (
    transition_step_state_in_session,
)
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.photography_activity.get_worker_activity import get_worker_activity
from tests.fixtures.session_manager_world import (
    NOW,
    seed_item,
    seed_member,
    seed_open_shift,
    seed_pause_reason,
    seed_step,
    seed_task,
    seed_world,
    sm_ctx,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

T1 = NOW + timedelta(minutes=1)
T2 = NOW + timedelta(minutes=2)
T3 = NOW + timedelta(minutes=3)


@pytest.fixture
def dispatched(monkeypatch) -> list[list]:
    calls: list[list] = []

    async def _record(events):
        calls.append(list(events))

    monkeypatch.setattr(module.event_bus, "dispatch", _record)

    async def _shift_state(session, workspace_id, user_id):
        calls.append([("shift-state", user_id)])

    async def _steps_paused(workspace_id, step_ids):
        if step_ids:
            calls.append([("steps-paused", sorted(step_ids))])

    monkeypatch.setattr(module, "emit_worker_shift_state", _shift_state)
    monkeypatch.setattr(module, "emit_steps_paused", _steps_paused)
    return calls


class Client:
    """One running Session Manager instance, numbering its own requests."""

    def __init__(self, db_session, worker, instance_id="sm-a"):
        self.db_session = db_session
        self.worker = worker
        self.instance_id = instance_id
        self.sequence = 0

    async def send(self, activity, *, intent="set", take_over=False, now=T1, sequence=None, **extra) -> dict:
        if sequence is None:
            self.sequence += 1
            sequence = self.sequence
        body = {
            "instanceId": self.instance_id,
            "sequence": sequence,
            "intent": intent,
            "takeOver": take_over,
            "activity": activity,
            **extra,
        }
        return await set_worker_activity(
            sm_ctx(self.db_session, now=now, worker_id=self.worker.client_id, body=body)
        )

    async def heartbeat(self, activity=None, **kwargs) -> dict:
        return await self.send(activity, intent="heartbeat", **kwargs)


def photo(item) -> dict:
    return {"kind": "photography_task", "item": {"sku": item.sku}}


async def _setup(db_session, monkeypatch):
    world = await seed_world(db_session, monkeypatch)
    worker = await seed_member(db_session, world, f"pho-{world.ws[-6:].lower()}", sections=[world.photography])
    return world, worker


async def _item_with_task(db_session, world, sku, task_state=TaskStateEnum.WORKING):
    item = await seed_item(db_session, world, sku=sku, article_number=f"A-{sku}")
    task = await seed_task(db_session, world, item, task_state)
    return item, task


async def _records(db_session, step) -> list[StepStateRecord]:
    return list(
        (
            await db_session.execute(
                select(StepStateRecord)
                .where(StepStateRecord.step_id == step.client_id)
                .order_by(StepStateRecord.entered_at, StepStateRecord.created_at)
            )
        ).scalars()
    )


async def _open_record(db_session, step) -> StepStateRecord | None:
    return await db_session.scalar(
        select(StepStateRecord).where(
            StepStateRecord.step_id == step.client_id, StepStateRecord.exited_at.is_(None)
        )
    )


async def _photo_steps(db_session, world, task) -> list[TaskStep]:
    return list(
        (
            await db_session.execute(
                select(TaskStep)
                .where(TaskStep.task_id == task.client_id, TaskStep.working_section_id == world.photography.client_id)
                .order_by(TaskStep.created_at)
            )
        ).scalars()
    )


async def _working_records_of(db_session, worker) -> list[StepStateRecord]:
    return list(
        (
            await db_session.execute(
                select(StepStateRecord).where(
                    StepStateRecord.credited_user_id == worker.client_id,
                    StepStateRecord.state == TaskStepStateEnum.WORKING,
                    StepStateRecord.exited_at.is_(None),
                )
            )
        ).scalars()
    )


# --------------------------------------------------------------------------- start / resume / switch / leave


async def test_start_runs_the_pending_photography_step_for_the_photographer(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "ST-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)

    result = await Client(db_session, worker).send(photo(item), sessionRef="session_1", now=T1)

    assert result["applied"] == "started"
    assert result["activity"] == {
        "workerId": worker.client_id,
        "ownerInstanceId": "sm-a",
        "lastSequence": 1,
        "current": {
            "kind": "photography_task",
            "itemId": item.client_id,
            "item": {"sku": "ST-1", "articleNumber": "A-ST-1"},
            "photographyRef": step.client_id,
            "pauseReasonId": None,
            "since": T1.isoformat(),
            "sessionRef": "session_1",
        },
        "lastHeartbeatAt": T1.isoformat(),
        "heartbeatExpiresAt": (T1 + timedelta(minutes=3)).isoformat(),
        "ended": None,
    }
    await db_session.refresh(step)
    assert step.state == TaskStepStateEnum.WORKING
    assert step.assigned_worker_id == worker.client_id
    record = await _open_record(db_session, step)
    assert (record.state, record.entered_at, record.credited_user_id) == (
        TaskStepStateEnum.WORKING, T1, worker.client_id
    )
    assert len(dispatched) == 1 and dispatched[0], "events are dispatched once, after the commit"


async def test_returning_to_a_paused_step_resumes_it(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "RS-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PAUSED, worker=worker)

    result = await Client(db_session, worker).send(photo(item))

    assert result["applied"] == "resumed"
    await db_session.refresh(step)
    assert step.state == TaskStepStateEnum.WORKING


async def test_switching_items_pauses_the_old_step_and_starts_the_new_one_atomically(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "SW-A")
    item_b, task_b = await _item_with_task(db_session, world, "SW-B")
    step_a = await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    step_b = await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item_a), now=T1)

    result = await client.send(photo(item_b), now=T2)

    assert result["applied"] == "switched"
    assert result["activity"]["current"]["photographyRef"] == step_b.client_id
    paused = await _open_record(db_session, step_a)
    assert (paused.state, paused.entered_at) == (TaskStepStateEnum.PAUSED, T2)
    assert paused.transition_reason == TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value
    assert paused.description == "switched to A-SW-B"
    assert [r.step_id for r in await _working_records_of(db_session, worker)] == [step_b.client_id]


async def test_leaving_the_session_pauses_the_step_and_clears_the_activity(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "LV-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)

    result = await client.send(None, now=T2)

    assert result["applied"] == "paused"
    assert result["activity"]["current"] is None
    assert result["activity"]["ended"] is None
    paused = await _open_record(db_session, step)
    assert (paused.state, paused.transition_reason, paused.description) == (
        TaskStepStateEnum.PAUSED, TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value, "left session"
    )


async def test_leaving_when_nothing_runs_is_unchanged(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)

    result = await Client(db_session, worker).send(None)

    assert result["applied"] == "unchanged"
    assert result["activity"]["current"] is None


async def test_setting_the_current_item_again_only_refreshes_the_heartbeat(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "SAME-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)
    before = len(await _records(db_session, step))

    result = await client.send(photo(item), now=T2)

    assert result["applied"] == "unchanged"
    assert result["activity"]["lastHeartbeatAt"] == T2.isoformat()
    assert result["activity"]["current"]["since"] == T1.isoformat()
    assert len(await _records(db_session, step)) == before


# --------------------------------------------------------------------------- which step, which task


async def test_a_ready_task_without_photography_gets_a_step_and_goes_back_to_work(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "RDY-1", TaskStateEnum.READY)
    await seed_step(db_session, world, task, world.other_section, TaskStepStateEnum.COMPLETED)

    result = await Client(db_session, worker).send(photo(item))

    assert result["applied"] == "started"
    [step] = await _photo_steps(db_session, world, task)
    assert result["activity"]["current"]["photographyRef"] == step.client_id
    assert (step.state, step.assigned_worker_id) == (TaskStepStateEnum.WORKING, worker.client_id)
    await db_session.refresh(task)
    assert task.state == TaskStateEnum.WORKING


async def test_an_unfinished_task_without_photography_gets_a_step(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "ADD-1")
    restoration = await seed_step(db_session, world, task, world.other_section, TaskStepStateEnum.PAUSED)

    await Client(db_session, worker).send(photo(item))

    [step] = await _photo_steps(db_session, world, task)
    assert step.state == TaskStepStateEnum.WORKING
    await db_session.refresh(restoration)
    assert restoration.state == TaskStepStateEnum.PAUSED


async def test_completed_photography_history_is_ignored_and_a_new_step_is_added(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "HIST-1", TaskStateEnum.READY)
    done = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.COMPLETED)

    result = await Client(db_session, worker).send(photo(item))

    steps = await _photo_steps(db_session, world, task)
    assert len(steps) == 2
    assert result["activity"]["current"]["photographyRef"] != done.client_id


@pytest.mark.parametrize("task_state", [None, TaskStateEnum.RESOLVED, TaskStateEnum.CANCELLED], ids=["no-task", "resolved", "cancelled"])
async def test_no_usable_task_is_409_and_the_running_activity_keeps_running(db_session, monkeypatch, dispatched, task_state):
    world, worker = await _setup(db_session, monkeypatch)
    running_item, running_task = await _item_with_task(db_session, world, "KEEP-1")
    running = await seed_step(db_session, world, running_task, world.photography, TaskStepStateEnum.PENDING)
    orphan = await seed_item(db_session, world, sku="ORPH-1")
    if task_state is not None:
        await seed_task(db_session, world, orphan, task_state)
    client = Client(db_session, worker)
    await client.send(photo(running_item), now=T1)

    with pytest.raises(ConflictError) as refused:
        await client.send(photo(orphan), now=T2)

    assert str(refused.value).startswith("NO_PHOTOGRAPHY_TASK: ")
    await db_session.refresh(running)
    assert running.state == TaskStepStateEnum.WORKING


async def test_an_unknown_item_is_404(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)

    with pytest.raises(NotFound) as refused:
        await Client(db_session, worker).send({"kind": "photography_task", "item": {"sku": "NOPE-9"}})
    assert str(refused.value).startswith("ITEM_NOT_FOUND: ")


async def test_a_step_assigned_to_someone_else_is_reassigned_to_the_photographer(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    colleague = await seed_member(db_session, world, f"col-{world.ws[-6:].lower()}", sections=[world.photography])
    item, task = await _item_with_task(db_session, world, "REA-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PAUSED, worker=colleague)

    await Client(db_session, worker).send(photo(item))

    await db_session.refresh(step)
    assert (step.assigned_worker_id, step.state) == (worker.client_id, TaskStepStateEnum.WORKING)
    assert (await _open_record(db_session, step)).credited_user_id == worker.client_id


async def test_a_step_another_worker_is_running_is_stopped_on_their_account_first(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    colleague = await seed_member(db_session, world, f"run-{world.ws[-6:].lower()}", sections=[world.photography])
    item, task = await _item_with_task(db_session, world, "TKO-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=colleague)

    await Client(db_session, worker).send(photo(item), now=T1)

    records = await _records(db_session, step)
    assert [(r.state, r.credited_user_id, r.exited_at) for r in records[-3:]] == [
        (TaskStepStateEnum.WORKING, colleague.client_id, T1),
        (TaskStepStateEnum.PAUSED, colleague.client_id, T1),
        (TaskStepStateEnum.WORKING, worker.client_id, None),
    ]


async def test_other_task_work_in_manager_is_auto_paused_but_a_batch_step_keeps_running(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    other_item, other_task = await _item_with_task(db_session, world, "OTH-1")
    other = await seed_step(db_session, world, other_task, world.other_section, TaskStepStateEnum.WORKING, worker=worker)
    batch_item, batch_task = await _item_with_task(db_session, world, "BAT-1")
    batch = await seed_step(
        db_session, world, batch_task, world.other_section, TaskStepStateEnum.WORKING, worker=worker,
        allows_batch_working=True,
    )
    item, task = await _item_with_task(db_session, world, "PHO-1")
    await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)

    await Client(db_session, worker).send(photo(item))

    paused = await _open_record(db_session, other)
    assert (paused.state, paused.transition_reason) == (
        TaskStepStateEnum.PAUSED, TransitionReasonEnum.OTHER_TASK_PRIORITY.value
    )
    await db_session.refresh(batch)
    assert batch.state == TaskStepStateEnum.WORKING


# --------------------------------------------------------------------------- ordering, ownership, heartbeats


async def test_a_retry_or_late_duplicate_is_stale_ignored(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "SEQ-A")
    item_b, task_b = await _item_with_task(db_session, world, "SEQ-B")
    await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    step_b = await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item_a), sequence=5, now=T1)

    retry = await client.send(photo(item_a), sequence=5, now=T2)
    late = await client.send(photo(item_b), sequence=4, now=T2)

    assert (retry["applied"], late["applied"]) == ("stale_ignored", "stale_ignored")
    assert late["activity"]["current"]["itemId"] == item_a.client_id
    assert late["activity"]["lastSequence"] == 5
    await db_session.refresh(step_b)
    assert step_b.state == TaskStepStateEnum.PENDING


async def test_another_instance_needs_take_over_while_the_owner_is_running(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "OWN-A")
    item_b, task_b = await _item_with_task(db_session, world, "OWN-B")
    await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    step_b = await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)
    owner = Client(db_session, worker, "sm-a")
    other = Client(db_session, worker, "sm-b")
    await owner.send(photo(item_a), now=T1)

    for attempt in (other.send(photo(item_b), now=T2), other.heartbeat(photo(item_a), now=T2)):
        with pytest.raises(ConflictError) as refused:
            await attempt
        assert str(refused.value).startswith("INSTANCE_SUPERSEDED: ")
    await db_session.refresh(step_b)
    assert step_b.state == TaskStepStateEnum.PENDING

    taken = await other.send(photo(item_b), take_over=True, now=T3)

    assert (taken["applied"], taken["activity"]["ownerInstanceId"]) == ("switched", "sm-b")
    with pytest.raises(ConflictError):
        await owner.heartbeat(photo(item_a), now=T3)


async def test_any_instance_may_start_when_nothing_is_running(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "FREE-1")
    await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    await Client(db_session, worker, "sm-a").send(None, now=T1)

    result = await Client(db_session, worker, "sm-b").send(photo(item), now=T2)

    assert (result["applied"], result["activity"]["ownerInstanceId"]) == ("started", "sm-b")


async def test_a_heartbeat_never_transitions_even_when_it_names_another_item(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "HB-A")
    item_b, task_b = await _item_with_task(db_session, world, "HB-B")
    await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    step_b = await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item_a), now=T1)

    result = await client.heartbeat(photo(item_b), now=T2)

    assert result["applied"] == "unchanged"
    assert result["activity"]["current"]["itemId"] == item_a.client_id
    assert result["activity"]["lastHeartbeatAt"] == T2.isoformat()
    await db_session.refresh(step_b)
    assert step_b.state == TaskStepStateEnum.PENDING


async def test_a_step_paused_in_manager_ends_the_activity_and_a_heartbeat_does_not_restart_it(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "MGR-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)
    manager_ctx = ServiceContext(
        identity={"user_id": world.admin.client_id, "workspace_id": world.ws}, incoming_data={}, session=db_session,
    )
    await transition_step_state_in_session(
        manager_ctx, task_id=task.client_id, step_id=step.client_id,
        new_state=TaskStepStateEnum.PAUSED, credited_user_id=worker.client_id, now=T2,
    )

    read = await get_worker_activity(sm_ctx(db_session, now=T2, worker_id=worker.client_id))
    beat = await client.heartbeat(photo(item), now=T3)

    assert read["activity"]["current"] is None
    assert read["activity"]["ended"] == {"reason": "changed_in_manager", "at": T2.isoformat()}
    assert beat["applied"] == "ended"
    assert beat["activity"]["ended"] == {"reason": "changed_in_manager", "at": T3.isoformat()}
    await db_session.refresh(step)
    assert step.state == TaskStepStateEnum.PAUSED

    again = await client.send(photo(item), take_over=True, now=T3 + timedelta(seconds=5))

    assert again["applied"] == "resumed"
    assert again["activity"]["ended"] is None


async def test_a_heartbeat_with_nothing_running_is_ended(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)

    result = await Client(db_session, worker).heartbeat(None)

    assert result["applied"] == "ended"
    assert result["activity"]["current"] is None


async def test_get_before_any_activity_is_an_empty_state(db_session, monkeypatch):
    world, worker = await _setup(db_session, monkeypatch)

    result = await get_worker_activity(sm_ctx(db_session, worker_id=worker.client_id))

    assert result["activity"] == {
        "workerId": worker.client_id, "ownerInstanceId": None, "lastSequence": None, "current": None,
        "lastHeartbeatAt": None, "heartbeatExpiresAt": None, "ended": None,
    }


# --------------------------------------------------------------------------- refusals


async def test_the_key_is_checked_before_the_body(db_session, monkeypatch):
    world, worker = await _setup(db_session, monkeypatch)
    with pytest.raises(SessionManagerAuthError):
        await set_worker_activity(sm_ctx(db_session, key="wrong", worker_id=worker.client_id, body="garbage"))


@pytest.mark.parametrize(
    "body",
    [
        "not-an-object",
        {"sequence": 1, "intent": "set", "activity": None},
        {"instanceId": "sm-a", "sequence": 0, "intent": "set", "activity": None},
        {"instanceId": "sm-a", "sequence": "1", "intent": "set", "activity": None},
        {"instanceId": "sm-a", "sequence": 1, "intent": "pause", "activity": None},
        {"instanceId": "sm-a", "sequence": 1, "intent": "set"},
        {"instanceId": "sm-a", "sequence": 1, "intent": "set", "activity": {"kind": "photography_task"}},
        {"instanceId": "sm-a", "sequence": 1, "intent": "set",
         "activity": {"kind": "photography_task", "item": {"sku": "X-1"}, "pauseReasonId": "par_1"}},
        {"instanceId": "sm-a", "sequence": 1, "intent": "set", "activity": {"kind": "coffee"}},
    ],
    ids=["not-object", "no-instance", "sequence-0", "sequence-string", "bad-intent", "no-activity-key",
         "no-item", "pause-reason-on-task", "bad-kind"],
)
async def test_malformed_bodies_are_invalid_request(db_session, monkeypatch, body):
    world, worker = await _setup(db_session, monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await set_worker_activity(sm_ctx(db_session, worker_id=worker.client_id, body=body))
    assert str(refused.value).startswith("INVALID_REQUEST: ")


async def test_the_worker_must_be_a_current_photographer(db_session, monkeypatch):
    world, worker = await _setup(db_session, monkeypatch)
    restorer = await seed_member(db_session, world, f"res-{world.ws[-6:].lower()}", sections=[world.other_section])
    body = {"instanceId": "sm-a", "sequence": 1, "intent": "set", "activity": None}

    with pytest.raises(ValidationError) as not_photographer:
        await set_worker_activity(sm_ctx(db_session, worker_id=restorer.client_id, body=body))
    with pytest.raises(NotFound) as unknown:
        await set_worker_activity(sm_ctx(db_session, worker_id="usr_unknown", body=body))

    assert str(not_photographer.value).startswith("WORKER_NOT_PHOTOGRAPHER: ")
    assert str(unknown.value).startswith("WORKER_NOT_FOUND: ")


async def _manager_moves(db_session, world, task, step, new_state, *, credited, now):
    ctx = ServiceContext(
        identity={"user_id": world.admin.client_id, "workspace_id": world.ws}, incoming_data={}, session=db_session,
    )
    await transition_step_state_in_session(
        ctx, task_id=task.client_id, step_id=step.client_id, new_state=new_state, credited_user_id=credited, now=now,
    )


async def test_a_colleague_taking_the_step_over_in_manager_ends_the_activity(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    colleague = await seed_member(db_session, world, f"tk-{world.ws[-6:].lower()}", sections=[world.photography])
    item, task = await _item_with_task(db_session, world, "COL-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)
    await _manager_moves(db_session, world, task, step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T2)
    await _manager_moves(db_session, world, task, step, TaskStepStateEnum.WORKING, credited=colleague.client_id, now=T2)

    beat = await client.heartbeat(photo(item), now=T3)

    assert (beat["applied"], beat["activity"]["ended"]["reason"]) == ("ended", "changed_in_manager")
    assert (await _open_record(db_session, step)).credited_user_id == colleague.client_id


async def test_any_successful_set_clears_ended(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CLR-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)
    await _manager_moves(db_session, world, task, step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T2)
    assert (await client.heartbeat(photo(item), now=T2))["activity"]["ended"] is not None

    result = await client.send(None, now=T3)

    assert (result["applied"], result["activity"]["ended"]) == ("unchanged", None)


async def test_two_concurrent_sets_for_one_photographer_serialise_on_the_activity_row(db_session, monkeypatch, dispatched):
    """Contract §6.1: time is never left running on two items. A referee session holds the
    worker's activity row while two `set`s for different items arrive from two instances;
    once it lets go they must apply one after the other (precedent:
    `test_process_step_transition_lock_order.py`)."""
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "CC-A")
    item_b, task_b = await _item_with_task(db_session, world, "CC-B")
    await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)
    await Client(db_session, worker, "sm-0").send(None)  # creates the worker's activity row
    await db_session.commit()
    held, release = asyncio.Event(), asyncio.Event()

    async def _referee():
        async for session in get_db_session():
            await session.execute(
                select(PhotographyWorkerActivity)
                .where(PhotographyWorkerActivity.worker_id == worker.client_id)
                .with_for_update()
            )
            held.set()
            await asyncio.wait_for(release.wait(), timeout=10)
            await session.commit()
            return

    async def _request(instance_id, item):
        async for session in get_db_session():
            body = {"instanceId": instance_id, "sequence": 1, "intent": "set", "takeOver": True, "activity": photo(item)}
            return await set_worker_activity(sm_ctx(session, worker_id=worker.client_id, body=body))

    referee = asyncio.create_task(_referee())
    await asyncio.wait_for(held.wait(), timeout=5)
    requests = asyncio.gather(_request("sm-a", item_a), _request("sm-b", item_b))
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(requests), timeout=0.75)
    finally:
        release.set()
        await asyncio.wait_for(referee, timeout=10)
    results = await asyncio.wait_for(requests, timeout=15)

    assert sorted(r["applied"] for r in results) == ["started", "switched"]
    async for check in get_db_session():
        running = (
            await check.execute(
                select(StepStateRecord.step_id).where(
                    StepStateRecord.credited_user_id == worker.client_id,
                    StepStateRecord.state == TaskStepStateEnum.WORKING,
                    StepStateRecord.exited_at.is_(None),
                )
            )
        ).scalars().all()
        break
    assert len(running) == 1


async def test_a_request_that_waited_for_the_lock_never_closes_a_record_before_it_began(db_session, monkeypatch, dispatched):
    """A request is stamped when it arrives (`ctx.now`) but may wait behind another request
    for the same worker. It must record at the time it actually applies, or it would close
    the other request's WORKING record before that record began. Deterministic form of the
    race the concurrency test above surfaced."""
    world, worker = await _setup(db_session, monkeypatch)
    item_a, task_a = await _item_with_task(db_session, world, "WAIT-A")
    item_b, task_b = await _item_with_task(db_session, world, "WAIT-B")
    step_a = await seed_step(db_session, world, task_a, world.photography, TaskStepStateEnum.PENDING)
    await seed_step(db_session, world, task_b, world.photography, TaskStepStateEnum.PENDING)

    def body(instance_id, item):
        return {"instanceId": instance_id, "sequence": 1, "intent": "set", "takeOver": True, "activity": photo(item)}

    waited = sm_ctx(db_session, worker_id=worker.client_id, body=body("sm-b", item_b))  # stamped first
    await asyncio.sleep(0.01)
    await set_worker_activity(sm_ctx(db_session, worker_id=worker.client_id, body=body("sm-a", item_a)))

    result = await set_worker_activity(waited)

    assert result["applied"] == "switched"
    for record in await _records(db_session, step_a):
        assert record.exited_at is None or record.exited_at >= record.entered_at


# =========================================================================== non_task (stage 3, contract §6.4)


def non_task(reason, item=None, **extra) -> dict:
    activity = {"kind": "non_task", "pauseReasonId": reason.client_id, **extra}
    if item is not None:
        activity["item"] = {"sku": item.sku} if hasattr(item, "sku") else item
    return activity


async def _declared(db_session, worker) -> list[UserDeclaredStateRecord]:
    return list(
        (
            await db_session.execute(
                select(UserDeclaredStateRecord)
                .where(UserDeclaredStateRecord.user_id == worker.client_id)
                .order_by(UserDeclaredStateRecord.entered_at, UserDeclaredStateRecord.client_id)
            )
        ).scalars()
    )


async def _shift_records(db_session, worker) -> list[UserShiftStateRecord]:
    return list(
        (
            await db_session.execute(
                select(UserShiftStateRecord)
                .where(UserShiftStateRecord.user_id == worker.client_id)
                .order_by(UserShiftStateRecord.entered_at, UserShiftStateRecord.client_id)
            )
        ).scalars()
    )


async def _non_task_setup(db_session, monkeypatch, *, clocked_in=True):
    world, worker = await _setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Product photos")
    if clocked_in:
        await seed_open_shift(db_session, world, worker, started_at=NOW - timedelta(minutes=30))
    return world, worker, reason


async def test_non_task_records_a_declared_state_under_the_configured_reason(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    item = await seed_item(db_session, world, sku="PUB-1", article_number="A-PUB-1")

    result = await Client(db_session, worker).send(non_task(reason, item), now=T1)

    assert result["applied"] == "started"
    assert result["activity"]["current"] == {
        "kind": "non_task", "itemId": item.client_id, "item": {"sku": "PUB-1", "articleNumber": "A-PUB-1"},
        "photographyRef": None, "pauseReasonId": reason.client_id, "since": T1.isoformat(), "sessionRef": None,
    }
    [declared] = await _declared(db_session, worker)
    assert (declared.pause_reason_id, declared.description, declared.entered_at, declared.exited_at) == (
        reason.client_id, "photographing A-PUB-1", T1, None
    )
    assert [("shift-state", worker.client_id)] in dispatched


async def test_non_task_clocks_a_photographer_in_through_the_ordinary_clock_in(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch, clocked_in=False)

    await Client(db_session, worker).send(non_task(reason, description="studio prep"), now=T1)

    shift = await _shift_records(db_session, worker)
    # Same `entered_at` for the marker and the open record, and ULIDs do not sort by
    # creation: identify records by state, never by position.
    assert [r.entered_at for r in shift if r.state == UserShiftStateEnum.STARTED_SHIFT] == [T1]
    assert [r for r in shift if r.state != UserShiftStateEnum.STARTED_SHIFT and r.exited_at is None]
    [declared] = await _declared(db_session, worker)
    assert declared.description == "studio prep"


async def test_non_task_does_not_clock_in_again_when_already_clocked_in(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)

    await Client(db_session, worker).send(non_task(reason, description="x"), now=T1)

    markers = [r for r in await _shift_records(db_session, worker) if r.state == UserShiftStateEnum.STARTED_SHIFT]
    assert len(markers) == 1


async def test_an_unmatched_item_is_accepted_without_a_link(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)

    result = await Client(db_session, worker).send(non_task(reason, {"sku": "NOT-IMPORTED-7"}), now=T1)

    assert (result["activity"]["current"]["itemId"], result["activity"]["current"]["item"]) == (None, None)
    [declared] = await _declared(db_session, worker)
    assert declared.description == "photographing NOT-IMPORTED-7"


async def test_switching_from_photography_to_non_task_pauses_the_step_with_changed_active_item(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "P2N-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    published = await seed_item(db_session, world, sku="P2N-PUB", article_number="A-P2N-PUB")
    client = Client(db_session, worker)
    await client.send(photo(item), now=T1)

    result = await client.send(non_task(reason, published), now=T2)

    assert result["applied"] == "switched"
    paused = await _open_record(db_session, step)
    assert (paused.state, paused.transition_reason, paused.description) == (
        TaskStepStateEnum.PAUSED, TransitionReasonEnum.ACTIVE_ITEM_CHANGED.value, "switched to A-P2N-PUB"
    )
    [declared] = await _declared(db_session, worker)
    assert declared.exited_at is None


async def test_switching_from_non_task_to_photography_closes_the_declared_state(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "N2P-1")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    client = Client(db_session, worker)
    await client.send(non_task(reason, description="x"), now=T1)

    result = await client.send(photo(item), now=T2)

    assert result["applied"] == "switched"
    [declared] = await _declared(db_session, worker)
    assert (declared.exited_at, declared.closed_by_id) == (T2, worker.client_id)
    await db_session.refresh(step)
    assert step.state == TaskStepStateEnum.WORKING


async def test_leaving_non_task_closes_the_declared_state(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    client = Client(db_session, worker)
    await client.send(non_task(reason, description="x"), now=T1)

    result = await client.send(None, now=T2)

    assert result["applied"] == "paused"
    [declared] = await _declared(db_session, worker)
    assert declared.exited_at == T2


async def test_the_same_non_task_again_is_unchanged_and_another_reason_switches(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    other_reason = await seed_pause_reason(db_session, world, "Editing")
    item = await seed_item(db_session, world, sku="SAME-NT", article_number="A-SAME-NT")
    client = Client(db_session, worker)
    await client.send(non_task(reason, item), now=T1)

    same = await client.send(non_task(reason, item), now=T2)
    other = await client.send(non_task(other_reason, item), now=T3)

    assert (same["applied"], other["applied"]) == ("unchanged", "switched")
    declared = await _declared(db_session, worker)
    assert [(d.pause_reason_id, d.exited_at) for d in declared] == [
        (reason.client_id, T3), (other_reason.client_id, None),
    ]


async def test_non_task_pauses_other_task_work_with_the_configured_reason(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    other_item, other_task = await _item_with_task(db_session, world, "NTO-1")
    other = await seed_step(db_session, world, other_task, world.other_section, TaskStepStateEnum.WORKING, worker=worker)

    await Client(db_session, worker).send(non_task(reason, description="x"), now=T1)

    paused = await _open_record(db_session, other)
    assert (paused.state, paused.pause_reason_id) == (TaskStepStateEnum.PAUSED, reason.client_id)
    assert [("steps-paused", [other.client_id])] in dispatched


async def test_a_declared_state_opened_in_manager_is_replaced(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    lunch = await seed_pause_reason(db_session, world, "Lunch")
    db_session.add(UserDeclaredStateRecord(
        workspace_id=world.ws, user_id=worker.client_id, pause_reason_id=lunch.client_id,
        entered_at=NOW - timedelta(minutes=5), created_by_id=worker.client_id,
    ))
    await db_session.flush()

    await Client(db_session, worker).send(non_task(reason, description="x"), now=T1)

    declared = await _declared(db_session, worker)
    assert [(d.pause_reason_id, d.exited_at) for d in declared] == [(lunch.client_id, T1), (reason.client_id, None)]


async def test_a_declared_state_closed_in_manager_ends_the_activity(db_session, monkeypatch, dispatched):
    world, worker, reason = await _non_task_setup(db_session, monkeypatch)
    client = Client(db_session, worker)
    await client.send(non_task(reason, description="x"), now=T1)
    [declared] = await _declared(db_session, worker)
    declared.exited_at = T2
    declared.closed_by_id = world.admin.client_id
    await db_session.flush()

    beat = await client.heartbeat(non_task(reason, description="x"), now=T3)

    assert (beat["applied"], beat["activity"]["ended"]["reason"]) == ("ended", "changed_in_manager")


@pytest.mark.parametrize(
    "variant", ["unknown", "blocker", "deleted", "other-section-only", "other-worker-only"],
)
async def test_a_reason_session_manager_may_not_use_is_pause_reason_invalid(db_session, monkeypatch, dispatched, variant):
    world, worker, _ = await _non_task_setup(db_session, monkeypatch)
    colleague = await seed_member(db_session, world, f"pr-{world.ws[-6:].lower()}", sections=[world.photography])
    if variant == "unknown":
        reason = PauseReason(client_id="par_unknown")
    else:
        reason = await seed_pause_reason(
            db_session, world, f"r-{variant}",
            pause_type=PauseTypeEnum.BLOCKER if variant == "blocker" else PauseTypeEnum.PERSONAL,
            deleted=variant == "deleted",
        )
        if variant == "other-section-only":
            db_session.add(PauseReasonWorkingSectionLink(
                workspace_id=world.ws, pause_reason_id=reason.client_id, working_section_id=world.other_section.client_id,
            ))
        if variant == "other-worker-only":
            db_session.add(PauseReasonUserLink(
                workspace_id=world.ws, pause_reason_id=reason.client_id, user_id=colleague.client_id,
            ))
        await db_session.flush()

    with pytest.raises(ValidationError) as refused:
        await Client(db_session, worker).send(non_task(reason, description="x"))

    assert str(refused.value).startswith("PAUSE_REASON_INVALID: ")
    assert await _declared(db_session, worker) == []


async def test_a_reason_requiring_a_description_needs_one_or_an_item(db_session, monkeypatch, dispatched):
    world, worker, _ = await _non_task_setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Explain", requires_description=True)
    client = Client(db_session, worker)

    with pytest.raises(ValidationError) as refused:
        await client.send(non_task(reason), now=T1)
    with_item = await client.send(non_task(reason, {"sku": "RAW-1"}), now=T2)

    assert str(refused.value).startswith("INVALID_REQUEST: ")
    assert with_item["applied"] == "started"


@pytest.mark.parametrize(
    "activity",
    [
        {"kind": "non_task"},
        {"kind": "non_task", "pauseReasonId": "  "},
        {"kind": "non_task", "pauseReasonId": "par_1", "item": "SKU-1"},
        {"kind": "non_task", "pauseReasonId": "par_1", "description": "x" * 513},
    ],
    ids=["no-reason", "blank-reason", "item-not-object", "description-too-long"],
)
async def test_malformed_non_task_bodies_are_invalid_request(db_session, monkeypatch, activity):
    world, worker = await _setup(db_session, monkeypatch)
    body = {"instanceId": "sm-a", "sequence": 1, "intent": "set", "activity": activity}
    with pytest.raises(ValidationError) as refused:
        await set_worker_activity(sm_ctx(db_session, worker_id=worker.client_id, body=body))
    assert str(refused.value).startswith("INVALID_REQUEST: ")


async def test_a_shift_left_open_past_its_work_day_is_closed_before_new_time_is_recorded(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Product photos")
    await seed_open_shift(db_session, world, worker, started_at=NOW - timedelta(days=2))

    await Client(db_session, worker).send(non_task(reason, description="x"), now=T1)

    records = await _shift_records(db_session, worker)
    old = [r for r in records if r.entered_at < NOW - timedelta(days=1)]
    assert old and all(r.exited_at is not None and r.exited_at < NOW for r in old)
    markers = [r for r in await _shift_records(db_session, worker) if r.state == UserShiftStateEnum.STARTED_SHIFT]
    assert [m.entered_at for m in markers][-1] == T1
