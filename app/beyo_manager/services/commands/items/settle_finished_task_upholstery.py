"""Settle the fabric of a task that ended finished.

When a task ends up READY / RESOLVED / CANCELLED / FAILED, any requirement on its items
that is still open describes fabric the books never closed:

| Task ends           | ``needs_ordering`` / ``ordered`` | ``available``     | ``in_use``             |
|---------------------|----------------------------------|-------------------|------------------------|
| READY / RESOLVED    | cancel (need released)           | complete (used)   | complete (used)        |
| CANCELLED / FAILED  | cancel (need released)           | cancel (released) | cancel (back to stock) |

- **Cancel** (2026-11-16, PRE-ORDER 29 / task #1014): fabric that never arrived was not
  allocated to this item, so recording it as used would double-count stock consumed
  elsewhere. Cancelling goes through ``cancel_requirements_in_session``.
- **Complete** (2026-12-09, owner decision): fabric that was allocated to a task that got
  done was used, whichever step used it. Before this, only an "upholstery installation"
  step transition consumed fabric (``_upholstery_installation_side_effect``, 2026-08-21), so
  fabric used before that date, in other sections (weaving: Danish Cord) or on tasks with
  no installation step stayed ``available`` forever: stored never decremented, in_need
  inflated, total_used short (prod: 88 requirements / 39 fabrics on 2026-12-09).
  Completing must never make finishing a task fail, so it uses the helpers'
  ``allow_short_stock`` mode: a bucket that would go negative is floored at 0 and the
  ledger row is marked (``stored_clamped_at_zero`` / ``in_use_clamped_at_zero``).

An item still on another task with work ahead keeps every requirement: that demand is real.

Called at command level, right after ``sync_task_stock_assignments`` and with the same
``changed`` list (every task whose state net-changed in the command), never inside the
``_task_state_transitions`` helpers — a helper-level call could act on an intermediate
READY the transaction never settles on (``remove_task_step``: ready -> in_queue).
``test_task_state_write_sites_are_registered`` enforces both directions.

Lock order: the caller already holds the task row (its own UPDATE); this locks the
requirement rows, then the inventory helpers lock the inventory row — the same relative
order ``delete_task`` uses (items -> task -> requirements -> inventory), minus the item
locks, which this path does not take.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.items.enums import ItemUpholsteryRequirementStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum
from beyo_manager.domain.upholstery.enums import InventoryMovementTriggerEnum
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.items.item_upholstery_requirement import (
    ItemUpholsteryRequirement,
)
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.services.commands.items.cancel_upholstery_requirements import (
    CancelledRequirement,
    cancel_requirements_in_session,
)
from beyo_manager.services.commands.upholstery._inventory_history import (
    InventoryMovementContext,
)
from beyo_manager.services.commands.upholstery._inventory_mutations import (
    complete_available_direct,
    finish_in_use,
)
from beyo_manager.services.infra.events.domain_event import WorkspaceEvent

FINISHED_TASK_STATES = frozenset(
    {
        TaskStateEnum.READY,
        TaskStateEnum.RESOLVED,
        TaskStateEnum.CANCELLED,
        TaskStateEnum.FAILED,
    }
)

# A task in one of these still has work ahead, so fabric it is waiting for is real demand.
UNFINISHED_TASK_STATES = frozenset(
    {
        TaskStateEnum.PENDING,
        TaskStateEnum.ASSIGNED,
        TaskStateEnum.WORKING,
        TaskStateEnum.STALLED,
    }
)

# The task got done: fabric it held was used.
DONE_TASK_STATES = frozenset({TaskStateEnum.READY, TaskStateEnum.RESOLVED})

# Fabric that never arrived: always cancelled.
NEVER_RECEIVED_REQUIREMENT_STATES = frozenset(
    {
        ItemUpholsteryRequirementStateEnum.NEEDS_ORDERING,
        ItemUpholsteryRequirementStateEnum.ORDERED,
    }
)

# Fabric allocated from stock: completed when the task got done, otherwise cancelled.
ALLOCATED_REQUIREMENT_STATES = frozenset(
    {
        ItemUpholsteryRequirementStateEnum.AVAILABLE,
        ItemUpholsteryRequirementStateEnum.IN_USE,
    }
)

SETTLEABLE_REQUIREMENT_STATES = NEVER_RECEIVED_REQUIREMENT_STATES | ALLOCATED_REQUIREMENT_STATES


@dataclass(frozen=True)
class CompletedRequirement:
    requirement_id: str
    item_upholstery_id: str
    upholstery_inventory_id: str | None
    previous_state: ItemUpholsteryRequirementStateEnum
    amount_meters: Decimal


@dataclass
class SettleOutcome:
    cancelled: list[CancelledRequirement] = field(default_factory=list)
    completed: list[CompletedRequirement] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.cancelled) + len(self.completed)


async def settle_finished_task_upholstery(
    session: AsyncSession,
    changed: Iterable[tuple[Task, TaskStateEnum]],
    *,
    workspace_id: str,
    actor_user_id: str | None,
    now: datetime,
    username: str | None = None,
) -> list[WorkspaceEvent]:
    """Settle the open requirements of tasks that ended finished (see the module table).

    ``changed`` is the same ``[(task, original_state), ...]`` list the caller passes to
    ``sync_task_stock_assignments``. Returns the post-commit events for the caller to
    dispatch; idempotent (a second call finds nothing to settle).
    """
    finished_task_ids = sorted(
        {
            task.client_id
            for task, _original_state in changed
            if task.state in FINISHED_TASK_STATES and not task.is_deleted
        }
    )
    if not finished_task_ids:
        return []

    outcome = await settle_upholstery_for_task_ids(
        session,
        finished_task_ids,
        workspace_id=workspace_id,
        actor_user_id=actor_user_id,
        now=now,
        username=username,
    )
    return settle_events(workspace_id, outcome)


async def settle_upholstery_for_task_ids(
    session: AsyncSession,
    task_ids: Iterable[str],
    *,
    workspace_id: str,
    actor_user_id: str | None,
    now: datetime,
    username: str | None = None,
    trigger: InventoryMovementTriggerEnum = InventoryMovementTriggerEnum.TASK_FINISHED,
    note: str | None = None,
) -> SettleOutcome:
    """Settle by task id; the caller guarantees these tasks are finished.

    Shared by the command-level hook above and the one-off cleanup script.
    """
    task_ids = sorted(set(task_ids))
    if not task_ids:
        return SettleOutcome()

    # The caller's state write must be visible to the "other unfinished task" check below.
    await session.flush()

    task_items = (
        await session.execute(
            select(TaskItem.task_id, TaskItem.item_id)
            .where(
                TaskItem.workspace_id == workspace_id,
                TaskItem.task_id.in_(task_ids),
                TaskItem.removed_at.is_(None),
            )
            .order_by(TaskItem.task_id.asc(), TaskItem.item_id.asc())
        )
    ).all()
    if not task_items:
        return SettleOutcome()

    item_ids = sorted({row.item_id for row in task_items})
    # An item still on another task with work ahead keeps its demand for that task.
    still_needed_item_ids = set(
        (
            await session.execute(
                select(TaskItem.item_id)
                .join(
                    Task,
                    (Task.client_id == TaskItem.task_id)
                    & (Task.workspace_id == workspace_id),
                )
                .where(
                    TaskItem.workspace_id == workspace_id,
                    TaskItem.item_id.in_(item_ids),
                    TaskItem.removed_at.is_(None),
                    TaskItem.task_id.not_in(task_ids),
                    Task.is_deleted.is_(False),
                    Task.state.in_(UNFINISHED_TASK_STATES),
                )
            )
        ).scalars()
    )

    task_states = dict(
        (
            await session.execute(
                select(Task.client_id, Task.state).where(
                    Task.workspace_id == workspace_id, Task.client_id.in_(task_ids)
                )
            )
        ).all()
    )

    # First finished task (by id) that links an item owns its ledger attribution; the item's
    # fabric counts as used when any of its finished tasks here got done.
    task_id_by_item: dict[str, str] = {}
    done_item_ids: set[str] = set()
    for row in task_items:
        if row.item_id in still_needed_item_ids:
            continue
        task_id_by_item.setdefault(row.item_id, row.task_id)
        if task_states.get(row.task_id) in DONE_TASK_STATES:
            done_item_ids.add(row.item_id)
    if not task_id_by_item:
        return SettleOutcome()

    rows = (
        await session.execute(
            select(ItemUpholsteryRequirement, ItemUpholstery.item_id)
            .join(
                ItemUpholstery,
                ItemUpholstery.client_id == ItemUpholsteryRequirement.item_upholstery_id,
            )
            .where(
                ItemUpholstery.workspace_id == workspace_id,
                ItemUpholstery.item_id.in_(sorted(task_id_by_item)),
                ItemUpholstery.is_deleted.is_(False),
                ItemUpholsteryRequirement.workspace_id == workspace_id,
                ItemUpholsteryRequirement.is_deleted.is_(False),
                ItemUpholsteryRequirement.state.in_(SETTLEABLE_REQUIREMENT_STATES),
            )
            .order_by(ItemUpholsteryRequirement.client_id.asc())
            .with_for_update(of=ItemUpholsteryRequirement)
        )
    ).all()

    outcome = SettleOutcome()
    for requirement, item_id in rows:
        # Re-check after the lock: a concurrent command may have moved it on.
        if requirement.state not in SETTLEABLE_REQUIREMENT_STATES:
            continue
        movement = InventoryMovementContext.system(
            session,
            trigger,
            actor_id=actor_user_id,
            username=username,
            task_id=task_id_by_item[item_id],
            item_id=item_id,
            note=note,
        )
        if (
            item_id in done_item_ids
            and requirement.state in ALLOCATED_REQUIREMENT_STATES
        ):
            outcome.completed.append(
                await _complete_requirement(
                    session,
                    requirement,
                    workspace_id=workspace_id,
                    actor_user_id=actor_user_id,
                    now=now,
                    movement=movement,
                )
            )
            continue
        outcome.cancelled.extend(
            await cancel_requirements_in_session(
                session=session,
                workspace_id=workspace_id,
                requirements=[requirement],
                actor_id=actor_user_id,
                now=now,
                movement=movement,
            )
        )
    if outcome.completed:
        await session.flush()
    return outcome


async def _complete_requirement(
    session: AsyncSession,
    requirement: ItemUpholsteryRequirement,
    *,
    workspace_id: str,
    actor_user_id: str | None,
    now: datetime,
    movement: InventoryMovementContext,
) -> CompletedRequirement:
    """Record allocated fabric of a done task as used; never refuses on stock."""
    previous_state = requirement.state
    amount = requirement.amount_meters or Decimal("0")
    inventory_id = requirement.upholstery_inventory_id
    if inventory_id is not None and amount > Decimal("0"):
        helper = (
            finish_in_use
            if previous_state == ItemUpholsteryRequirementStateEnum.IN_USE
            else complete_available_direct
        )
        await helper(
            session=session,
            workspace_id=workspace_id,
            upholstery_inventory_id=inventory_id,
            quantity=amount,
            source=requirement.source,
            movement=movement.for_requirement(
                requirement, to_state=ItemUpholsteryRequirementStateEnum.COMPLETED
            ),
            allow_short_stock=True,
        )
    requirement.state = ItemUpholsteryRequirementStateEnum.COMPLETED
    requirement.completed_at = now
    requirement.updated_at = now
    requirement.updated_by_id = actor_user_id
    return CompletedRequirement(
        requirement_id=requirement.client_id,
        item_upholstery_id=requirement.item_upholstery_id,
        upholstery_inventory_id=inventory_id,
        previous_state=previous_state,
        amount_meters=amount,
    )


def settle_events(workspace_id: str, outcome: SettleOutcome) -> list[WorkspaceEvent]:
    """One state-changed event per item upholstery: completed first, then failed."""
    completed_iups = sorted({row.item_upholstery_id for row in outcome.completed})
    return [
        WorkspaceEvent(
            event_name="item:upholstery-requirement-state-changed",
            client_id=item_upholstery_id,
            workspace_id=workspace_id,
            extra={"new_state": ItemUpholsteryRequirementStateEnum.COMPLETED.value},
        )
        for item_upholstery_id in completed_iups
    ] + requirement_failed_events(
        workspace_id,
        [row for row in outcome.cancelled if row.item_upholstery_id not in completed_iups],
    )


def requirement_failed_events(
    workspace_id: str, cancelled: Iterable[CancelledRequirement]
) -> list[WorkspaceEvent]:
    """The same event ``delete_task`` sends for each item upholstery it cancels."""
    return [
        WorkspaceEvent(
            event_name="item:upholstery-requirement-state-changed",
            client_id=item_upholstery_id,
            workspace_id=workspace_id,
            extra={"new_state": ItemUpholsteryRequirementStateEnum.FAILED.value},
        )
        for item_upholstery_id in sorted({row.item_upholstery_id for row in cancelled})
    ]
