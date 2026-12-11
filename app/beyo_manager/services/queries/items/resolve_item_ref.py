"""Resolve an external app's item reference to a Manager item, and pick its task.

Used by every key-authenticated caller that names an item it may have found anywhere
(Manager, Shopify, later Central Domain): the Session Manager integration today.
Contract: docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md §4.1.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.domain.task_steps.constants import TERMINAL_TASK_STATES
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskItemRoleEnum
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.tasks.task_step import TaskStep

ITEM_REF_MAX_LENGTH = 128
OPEN_STEP_STATES = (TaskStepStateEnum.PENDING, TaskStepStateEnum.WORKING, TaskStepStateEnum.PAUSED)

_AMBIGUOUS = object()


@dataclass(frozen=True)
class ItemRef:
    item_id: str | None = None
    article_number: str | None = None
    sku: str | None = None

    def describe(self) -> str:
        """The most human identifier, for descriptions and logs."""
        return self.article_number or self.sku or self.item_id or ""


def parse_item_ref(raw: Mapping[str, object] | None) -> ItemRef:
    """`{itemId?, articleNumber?, sku?}` → `ItemRef`. Values are trimmed; an empty value
    counts as absent. At least one is required (422 `INVALID_REQUEST`)."""
    raw = raw or {}
    values: dict[str, str | None] = {}
    for wire, field in (("itemId", "item_id"), ("articleNumber", "article_number"), ("sku", "sku")):
        value = raw.get(wire)
        if value is None:
            values[field] = None
            continue
        if not isinstance(value, str):
            raise ValidationError(f"INVALID_REQUEST: {wire} must be a string.")
        value = value.strip()
        if len(value) > ITEM_REF_MAX_LENGTH:
            raise ValidationError(f"INVALID_REQUEST: {wire} is longer than {ITEM_REF_MAX_LENGTH} characters.")
        values[field] = value or None
    ref = ItemRef(**values)
    if ref.item_id is None and ref.article_number is None and ref.sku is None:
        raise ValidationError("INVALID_REQUEST: an item reference needs itemId, articleNumber or sku.")
    return ref


async def _match_field(session: AsyncSession, workspace_id: str, column, value: str):
    """Exact first; otherwise a case-insensitive match, but only if it is unique.
    Returns the item, None, or `_AMBIGUOUS` (two live items differ only by case)."""
    live = (Item.workspace_id == workspace_id, Item.is_deleted.is_(False))
    item = await session.scalar(select(Item).where(*live, column == value))
    if item is not None:
        return item
    matches = list(
        (await session.scalars(select(Item).where(*live, func.lower(column) == value.lower()).limit(2))).all()
    )
    if len(matches) > 1:
        return _AMBIGUOUS
    return matches[0] if matches else None


async def resolve_item_ref(session: AsyncSession, workspace_id: str, ref: ItemRef) -> Item | None:
    """The live item `ref` names, or None.

    Each given field is resolved on its own (`itemId` exactly; `articleNumber` and `sku`
    exact, then unique case-insensitive). Then:
    - fields that resolved to **different** items → 409 `ITEM_REF_CONFLICT`;
    - otherwise the item they agree on (precedence `itemId` > `articleNumber` > `sku`
      only matters for which field is believed; a field that matches nothing or is
      ambiguous does not veto one that resolved);
    - nothing resolved but some field was ambiguous → 409 `ITEM_AMBIGUOUS`;
    - nothing resolved → None (the caller decides: 404 or, for non-task time, unlinked).
    """
    resolved: list[Item] = []
    ambiguous = False
    if ref.item_id is not None:
        item = await session.scalar(
            select(Item).where(
                Item.workspace_id == workspace_id,
                Item.client_id == ref.item_id,
                Item.is_deleted.is_(False),
            )
        )
        if item is not None:
            resolved.append(item)
    for column, value in ((Item.article_number, ref.article_number), (Item.sku, ref.sku)):
        if value is None:
            continue
        match = await _match_field(session, workspace_id, column, value)
        if match is _AMBIGUOUS:
            ambiguous = True
        elif match is not None:
            resolved.append(match)

    distinct = {item.client_id for item in resolved}
    if len(distinct) > 1:
        raise ConflictError(
            "ITEM_REF_CONFLICT: the item reference's fields point at different items."
        )
    if resolved:
        return resolved[0]
    if ambiguous:
        raise ConflictError(
            "ITEM_AMBIGUOUS: more than one item matches when case is ignored; "
            "send the exact spelling or itemId."
        )
    return None


def _primary_tasks_statement(workspace_id: str, item_id: str):
    return (
        select(Task)
        .join(TaskItem, TaskItem.task_id == Task.client_id)
        .where(
            Task.workspace_id == workspace_id,
            Task.is_deleted.is_(False),
            TaskItem.workspace_id == workspace_id,
            TaskItem.item_id == item_id,
            TaskItem.role == TaskItemRoleEnum.PRIMARY,
            TaskItem.removed_at.is_(None),
        )
        .order_by(Task.created_at.desc(), Task.client_id.desc())
    )


async def latest_primary_task(session: AsyncSession, workspace_id: str, item_id: str) -> Task | None:
    """The newest task holding the item as active PRIMARY, in any state."""
    return await session.scalar(_primary_tasks_statement(workspace_id, item_id).limit(1))


async def photography_target_task(
    session: AsyncSession, workspace_id: str, item_id: str, photography_section_id: str
) -> Task | None:
    """The task the photography integration works on for this item.

    Among the item's unfinished tasks (not RESOLVED/FAILED/CANCELLED; READY counts as
    unfinished — it can be reopened): the newest one that already has an open
    Photography step, otherwise the newest one. Not simply "the newest": production
    (2026-12-11) has 74 items on more than one unfinished task, and where only one holds
    the open Photography step it is the older task 21 times out of 30.
    """
    tasks = list(
        (
            await session.scalars(
                _primary_tasks_statement(workspace_id, item_id).where(
                    Task.state.not_in(TERMINAL_TASK_STATES)
                )
            )
        ).all()
    )
    if not tasks:
        return None
    with_open_photography = set(
        (
            await session.scalars(
                select(TaskStep.task_id).where(
                    TaskStep.workspace_id == workspace_id,
                    TaskStep.task_id.in_([task.client_id for task in tasks]),
                    TaskStep.working_section_id == photography_section_id,
                    TaskStep.is_deleted.is_(False),
                    TaskStep.state.in_(OPEN_STEP_STATES),
                )
            )
        ).all()
    )
    for task in tasks:
        if task.client_id in with_open_photography:
            return task
    return tasks[0]


async def open_photography_step(
    session: AsyncSession, workspace_id: str, task_id: str, photography_section_id: str
) -> TaskStep | None:
    """The task's open Photography step; the most recently created if several (scenario 4)."""
    return await session.scalar(
        select(TaskStep)
        .where(
            TaskStep.workspace_id == workspace_id,
            TaskStep.task_id == task_id,
            TaskStep.working_section_id == photography_section_id,
            TaskStep.is_deleted.is_(False),
            TaskStep.state.in_(OPEN_STEP_STATES),
        )
        .order_by(TaskStep.created_at.desc(), TaskStep.client_id.desc())
        .limit(1)
    )
