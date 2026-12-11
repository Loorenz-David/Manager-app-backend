"""Session Manager integration, stage 4: `POST /photography/items/complete` (contract v2 §7)
and `POST /photography/items/mark-time-inaccurate` (§7a).

Each test asserts outcomes at the service boundary: the response, and the step, record,
task and activity state Manager ends up holding.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.permissions import SessionManagerAuthError
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
from beyo_manager.services.commands.photography_activity import set_worker_activity as activity_module
from beyo_manager.services.commands.photography_activity.complete_photography import complete_photography
from beyo_manager.services.commands.photography_activity.mark_photography_time_inaccurate import (
    mark_photography_time_inaccurate,
)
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

    async def _quiet(*args, **kwargs):
        return None

    monkeypatch.setattr(activity_module.event_bus, "dispatch", _record)
    monkeypatch.setattr(activity_module, "emit_worker_shift_state", _quiet)
    monkeypatch.setattr(activity_module, "emit_steps_paused", _quiet)
    return calls


# --------------------------------------------------------------------------- helpers


async def _setup(db_session, monkeypatch):
    world = await seed_world(db_session, monkeypatch)
    worker = await seed_member(db_session, world, f"pho-{world.ws[-6:].lower()}", sections=[world.photography])
    return world, worker


async def _item_with_task(db_session, world, sku, task_state=TaskStateEnum.WORKING):
    item = await seed_item(db_session, world, sku=sku, article_number=f"A-{sku}")
    task = await seed_task(db_session, world, item, task_state)
    return item, task


async def _complete(db_session, worker, item_ref, *, now=T2, **extra) -> dict:
    body = {"workerId": worker.client_id, "item": item_ref, **extra}
    return await complete_photography(sm_ctx(db_session, now=now, body=body))


async def _mark(db_session, worker, item_ref, *, now=T3, **extra) -> dict:
    body = {"workerId": worker.client_id, "item": item_ref, **extra}
    return await mark_photography_time_inaccurate(sm_ctx(db_session, now=now, body=body))


_sequence = {"n": 0}


async def _activity(db_session, worker, activity, *, now=T1) -> dict:
    _sequence["n"] += 1
    body = {"instanceId": "sm-a", "sequence": _sequence["n"], "intent": "set", "activity": activity}
    return await set_worker_activity(sm_ctx(db_session, now=now, worker_id=worker.client_id, body=body))


def photo(item) -> dict:
    return {"kind": "photography_task", "item": {"sku": item.sku}}


async def _records(db_session, step) -> list[tuple]:
    rows = (
        await db_session.execute(
            select(StepStateRecord).where(StepStateRecord.step_id == step.client_id, StepStateRecord.is_deleted.is_(False))
        )
    ).scalars()
    return sorted(
        ((r.state, r.entered_at, r.exited_at, r.credited_user_id, r.recorded_time_marked_wrong) for r in rows),
        key=lambda r: (r[1], r[0].value, r[2] or r[1]),
    )


async def _fresh(db_session, model, client_id):
    return await db_session.scalar(
        select(model).where(model.client_id == client_id).execution_options(populate_existing=True)
    )


async def _manager_moves(db_session, world, task, step, new_state, *, credited, now):
    ctx = ServiceContext(
        identity={"user_id": world.admin.client_id, "workspace_id": world.ws}, incoming_data={}, session=db_session,
    )
    await transition_step_state_in_session(
        ctx, task_id=task.client_id, step_id=step.client_id, new_state=new_state, credited_user_id=credited, now=now,
    )


# --------------------------------------------------------------------------- complete


async def test_completing_the_recorded_item_closes_its_time_readies_the_task_and_ends_the_activity(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-1")
    started = await _activity(db_session, worker, photo(item), now=T1)
    step_id = started["activity"]["current"]["photographyRef"]
    dispatched.clear()

    result = await _complete(db_session, worker, {"sku": item.sku}, now=T2, photographyRef=step_id)

    assert result == {
        "result": "completed",
        "itemId": item.client_id,
        "photographyRef": step_id,
        "timeMarkedInaccurate": False,
        "task": {"state": "ready"},
    }
    step = await _fresh(db_session, TaskStep, step_id)
    assert step.state == TaskStepStateEnum.COMPLETED
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert working == [(TaskStepStateEnum.WORKING, T1, T2, worker.client_id, False)]
    assert (await _fresh(db_session, Task, task.client_id)).state == TaskStateEnum.READY
    state = await get_worker_activity(sm_ctx(db_session, worker_id=worker.client_id))
    assert state["activity"]["current"] is None
    assert state["activity"]["ended"]["reason"] == "completed"
    assert len(dispatched) == 1 and dispatched[0], "the completion's events are dispatched once, after the commit"


async def test_a_repeated_complete_is_already_completed_and_changes_nothing(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-2")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker)
    await _complete(db_session, worker, {"sku": item.sku}, now=T2)
    before = await _records(db_session, step)

    again = await _complete(db_session, worker, {"sku": item.sku}, now=T3)

    assert (again["result"], again["photographyRef"], again["task"]) == (
        "already_completed", step.client_id, {"state": "ready"},
    )
    assert await _records(db_session, step) == before


@pytest.mark.parametrize("start_state", [TaskStepStateEnum.PAUSED, TaskStepStateEnum.PENDING])
async def test_a_paused_or_pending_step_is_completed_through_working_at_the_same_instant(
    db_session, monkeypatch, dispatched, start_state
):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, f"CMP-{start_state.value[:3]}")
    step = await seed_step(db_session, world, task, world.photography, start_state, worker=worker)

    result = await _complete(db_session, worker, {"articleNumber": item.article_number}, now=T2)

    assert (result["result"], result["task"]["state"]) == ("completed", "ready")
    assert (await _fresh(db_session, TaskStep, step.client_id)).state == TaskStepStateEnum.COMPLETED
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert working == [(TaskStepStateEnum.WORKING, T2, T2, worker.client_id, False)]


async def test_a_task_with_another_open_step_stays_unready(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-OPEN")
    await seed_step(db_session, world, task, world.other_section, TaskStepStateEnum.PENDING)
    await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PAUSED, worker=worker)

    result = await _complete(db_session, worker, {"sku": item.sku})

    assert (result["result"], result["task"]["state"]) == ("completed", "working")


async def test_mark_time_inaccurate_on_complete_marks_the_closing_record_and_the_step(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-INACC")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING, worker=worker)

    result = await _complete(db_session, worker, {"sku": item.sku}, now=T2, markTimeInaccurate=True)

    assert (result["result"], result["timeMarkedInaccurate"]) == ("completed", True)
    assert (await _fresh(db_session, TaskStep, step.client_id)).recorded_time_marked_wrong is True
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert working == [(TaskStepStateEnum.WORKING, T2, T2, worker.client_id, True)]


async def test_already_completed_applies_a_requested_mark_and_false_never_clears_it(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-LATE")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker)
    await _complete(db_session, worker, {"sku": item.sku}, now=T2)

    marked = await _complete(db_session, worker, {"sku": item.sku}, now=T3, markTimeInaccurate=True)
    unmarked = await _complete(db_session, worker, {"sku": item.sku}, now=T3, markTimeInaccurate=False)

    assert (marked["result"], marked["timeMarkedInaccurate"]) == ("already_completed", True)
    assert (unmarked["result"], unmarked["timeMarkedInaccurate"]) == ("already_completed", True)
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert [r[4] for r in working] == [True]


async def test_photography_ref_pins_the_step_a_retry_was_about(db_session, monkeypatch, dispatched):
    """A retry arriving after a manager added a new Photography step completes nothing new."""
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-PIN")
    first = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker)
    await _complete(db_session, worker, {"sku": item.sku}, now=T2, photographyRef=first.client_id)
    second = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)

    retry = await _complete(db_session, worker, {"sku": item.sku}, now=T3, photographyRef=first.client_id)
    unpinned = await _complete(db_session, worker, {"sku": item.sku}, now=T3)

    assert (retry["result"], retry["photographyRef"]) == ("already_completed", first.client_id)
    assert (unpinned["result"], unpinned["photographyRef"]) == ("completed", second.client_id)


async def test_a_photography_ref_of_another_item_is_a_mismatch(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-MIS")
    other_item, other_task = await _item_with_task(db_session, world, "CMP-MIS-2")
    await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    other_step = await seed_step(db_session, world, other_task, world.photography, TaskStepStateEnum.PENDING)
    restoration = await seed_step(db_session, world, task, world.other_section, TaskStepStateEnum.PENDING)

    deleted_task = await seed_task(db_session, world, item, TaskStateEnum.WORKING)
    on_deleted = await seed_step(db_session, world, deleted_task, world.photography, TaskStepStateEnum.PENDING)
    deleted_task.is_deleted = True
    await db_session.flush()

    for ref in (other_step.client_id, restoration.client_id, on_deleted.client_id, "tsp_nope"):
        with pytest.raises(ConflictError, match="^PHOTOGRAPHY_REF_MISMATCH"):
            await _complete(db_session, worker, {"sku": item.sku}, photographyRef=ref)
    assert (await _fresh(db_session, TaskStep, other_step.client_id)).state == TaskStepStateEnum.PENDING


async def test_nothing_to_complete_is_no_photography_task(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    no_task = await seed_item(db_session, world, sku="CMP-NONE")
    no_step, _ = await _item_with_task(db_session, world, "CMP-NOSTEP")

    for item in (no_task, no_step):
        with pytest.raises(ConflictError, match="^NO_PHOTOGRAPHY_TASK"):
            await _complete(db_session, worker, {"sku": item.sku})
    with pytest.raises(NotFound, match="^ITEM_NOT_FOUND"):
        await _complete(db_session, worker, {"sku": "CMP-GHOST"})


async def test_a_skipped_step_named_by_ref_is_step_not_open(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "CMP-SKIP")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.SKIPPED)

    with pytest.raises(ConflictError, match="^STEP_NOT_OPEN"):
        await _complete(db_session, worker, {"sku": item.sku}, photographyRef=step.client_id)


async def test_a_colleague_running_the_step_is_paused_on_their_account_and_the_time_is_the_photographers(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    colleague = await seed_member(db_session, world, f"col-{world.ws[-6:].lower()}", sections=[world.photography])
    item, task = await _item_with_task(db_session, world, "CMP-COL")
    step = await seed_step(
        db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=colleague, entered_at=NOW,
    )

    result = await _complete(db_session, worker, {"sku": item.sku}, now=T2)

    assert result["result"] == "completed"
    fresh = await _fresh(db_session, TaskStep, step.client_id)
    assert (fresh.state, fresh.assigned_worker_id) == (TaskStepStateEnum.COMPLETED, worker.client_id)
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert sorted(working, key=lambda r: r[3] == worker.client_id) == [
        (TaskStepStateEnum.WORKING, NOW, T2, colleague.client_id, False),
        (TaskStepStateEnum.WORKING, T2, T2, worker.client_id, False),
    ]


async def test_completing_another_item_keeps_the_current_item_recording(db_session, monkeypatch, dispatched):
    """Publishing item B while the photographer is already on item A must not stop A's time."""
    world, worker = await _setup(db_session, monkeypatch)
    current, current_task = await _item_with_task(db_session, world, "CMP-CUR")
    published, published_task = await _item_with_task(db_session, world, "CMP-PUB")
    published_step = await seed_step(
        db_session, world, published_task, world.photography, TaskStepStateEnum.PAUSED, worker=worker,
    )
    started = await _activity(db_session, worker, photo(current), now=T1)
    current_step_id = started["activity"]["current"]["photographyRef"]

    result = await _complete(db_session, worker, {"sku": published.sku}, now=T2)

    assert result["result"] == "completed"
    assert (await _fresh(db_session, TaskStep, published_step.client_id)).state == TaskStepStateEnum.COMPLETED
    assert (await _fresh(db_session, TaskStep, current_step_id)).state == TaskStepStateEnum.WORKING
    open_record = await db_session.scalar(
        select(StepStateRecord).where(StepStateRecord.step_id == current_step_id, StepStateRecord.exited_at.is_(None))
    )
    assert (open_record.state, open_record.credited_user_id) == (TaskStepStateEnum.WORKING, worker.client_id)
    state = await get_worker_activity(sm_ctx(db_session, worker_id=worker.client_id))
    assert (state["activity"]["current"]["kind"], state["activity"]["current"]["photographyRef"]) == (
        "photography_task", current_step_id,
    )


async def test_completing_a_published_item_during_non_task_time_keeps_the_declared_state(
    db_session, monkeypatch, dispatched
):
    """Scenario 3 + D18: working on a published item as non_task, then republishing it."""
    world, worker = await _setup(db_session, monkeypatch)
    reason = await seed_pause_reason(db_session, world, "Product photos")
    await seed_open_shift(db_session, world, worker, started_at=NOW - timedelta(minutes=30))
    item, task = await _item_with_task(db_session, world, "CMP-NT")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING, worker=worker)
    await _activity(
        db_session, worker, {"kind": "non_task", "pauseReasonId": reason.client_id, "item": {"sku": item.sku}}, now=T1,
    )

    result = await _complete(db_session, worker, {"sku": item.sku}, now=T2, markTimeInaccurate=True)

    assert (result["result"], result["timeMarkedInaccurate"]) == ("completed", True)
    assert (await _fresh(db_session, TaskStep, step.client_id)).state == TaskStepStateEnum.COMPLETED
    declared = await db_session.scalar(
        select(UserDeclaredStateRecord)
        .where(UserDeclaredStateRecord.user_id == worker.client_id, UserDeclaredStateRecord.exited_at.is_(None))
        .execution_options(populate_existing=True)
    )
    assert declared is not None and declared.pause_reason_id == reason.client_id
    state = await get_worker_activity(sm_ctx(db_session, worker_id=worker.client_id))
    assert (state["activity"]["current"]["kind"], state["activity"]["ended"]) == ("non_task", None)


async def test_complete_refuses_bad_requests(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    outsider = await seed_member(db_session, world, f"out-{world.ws[-6:].lower()}")
    item, task = await _item_with_task(db_session, world, "CMP-BAD")
    step = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)

    with pytest.raises(SessionManagerAuthError):
        await complete_photography(sm_ctx(db_session, key="wrong", body={"workerId": worker.client_id, "item": {"sku": item.sku}}))
    for body in (
        None,
        [],
        {"item": {"sku": item.sku}},
        {"workerId": worker.client_id},
        {"workerId": worker.client_id, "item": {"sku": item.sku}, "markTimeInaccurate": "yes"},
    ):
        with pytest.raises(ValidationError, match="^INVALID_REQUEST"):
            await complete_photography(sm_ctx(db_session, body=body))
    with pytest.raises(ValidationError, match="^WORKER_NOT_PHOTOGRAPHER"):
        await _complete(db_session, outsider, {"sku": item.sku})
    assert (await _fresh(db_session, TaskStep, step.client_id)).state == TaskStepStateEnum.PENDING


# --------------------------------------------------------------------------- mark-time-inaccurate


async def test_mark_marks_the_completed_steps_latest_working_record_once(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "MRK-1")
    step = await seed_step(
        db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker, entered_at=NOW,
    )
    await _manager_moves(db_session, world, task, step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T1)
    await _complete(db_session, worker, {"sku": item.sku}, now=T2)
    dispatched.clear()

    first = await _mark(db_session, worker, {"sku": item.sku}, now=T3)
    second = await _mark(db_session, worker, {"itemId": item.client_id}, now=T3, photographyRef=step.client_id)

    assert first == {"result": "marked", "itemId": item.client_id, "photographyRef": step.client_id}
    assert second["result"] == "already_marked"
    assert (await _fresh(db_session, TaskStep, step.client_id)).recorded_time_marked_wrong is True
    working = [r for r in await _records(db_session, step) if r[0] == TaskStepStateEnum.WORKING]
    assert [(r[1], r[4]) for r in working] == [(NOW, False), (T2, True)]
    assert len(dispatched) == 1, "only the call that marked dispatches"


async def test_without_a_ref_mark_takes_the_step_completed_last_even_after_the_other_was_touched(
    db_session, monkeypatch, dispatched
):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "MRK-LAST")
    earlier = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker)
    await _complete(db_session, worker, {"sku": item.sku}, now=T1, photographyRef=earlier.client_id)
    later = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker)
    await _complete(db_session, worker, {"sku": item.sku}, now=T2, photographyRef=later.client_id)
    await _mark(db_session, worker, {"sku": item.sku}, now=T3, photographyRef=earlier.client_id)

    result = await _mark(db_session, worker, {"sku": item.sku}, now=T3 + timedelta(minutes=1))

    assert (result["result"], result["photographyRef"]) == ("marked", later.client_id)


async def test_mark_prefers_the_open_step(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "MRK-OPEN")
    open_step = await seed_step(
        db_session, world, task, world.photography, TaskStepStateEnum.WORKING, worker=worker, entered_at=NOW,
    )
    await _manager_moves(db_session, world, task, open_step, TaskStepStateEnum.PAUSED, credited=worker.client_id, now=T1)

    result = await _mark(db_session, worker, {"sku": item.sku}, now=T2)

    assert (result["result"], result["photographyRef"]) == ("marked", open_step.client_id)
    fresh = await _fresh(db_session, TaskStep, open_step.client_id)
    assert (fresh.state, fresh.recorded_time_marked_wrong) == (TaskStepStateEnum.PAUSED, True)


async def test_mark_refuses_what_has_no_time(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    never_worked, task = await _item_with_task(db_session, world, "MRK-PEND")
    pending = await seed_step(db_session, world, task, world.photography, TaskStepStateEnum.PENDING)
    no_task = await seed_item(db_session, world, sku="MRK-NONE")
    other, other_task = await _item_with_task(db_session, world, "MRK-OTHER")
    other_step = await seed_step(db_session, world, other_task, world.photography, TaskStepStateEnum.PENDING)

    with pytest.raises(ConflictError, match="^NO_RECORDED_TIME"):
        await _mark(db_session, worker, {"sku": never_worked.sku})
    with pytest.raises(ConflictError, match="^NO_PHOTOGRAPHY_TASK"):
        await _mark(db_session, worker, {"sku": no_task.sku})
    with pytest.raises(ConflictError, match="^PHOTOGRAPHY_REF_MISMATCH"):
        await _mark(db_session, worker, {"sku": never_worked.sku}, photographyRef=other_step.client_id)
    with pytest.raises(NotFound, match="^ITEM_NOT_FOUND"):
        await _mark(db_session, worker, {"sku": "MRK-GHOST"})
    with pytest.raises(ValidationError, match="^INVALID_REQUEST"):
        await mark_photography_time_inaccurate(sm_ctx(db_session, body={"workerId": worker.client_id}))
    assert (await _fresh(db_session, TaskStep, pending.client_id)).recorded_time_marked_wrong is False


async def test_the_pointer_row_is_untouched_by_mark(db_session, monkeypatch, dispatched):
    world, worker = await _setup(db_session, monkeypatch)
    item, task = await _item_with_task(db_session, world, "MRK-PTR")
    started = await _activity(db_session, worker, photo(item), now=T1)

    result = await _mark(db_session, worker, {"sku": item.sku}, now=T2)

    assert result["result"] == "marked"
    row = await db_session.scalar(
        select(PhotographyWorkerActivity)
        .where(PhotographyWorkerActivity.worker_id == worker.client_id)
        .execution_options(populate_existing=True)
    )
    assert (row.kind, row.step_id, row.ended_reason) == (
        "photography_task", started["activity"]["current"]["photographyRef"], None,
    )
