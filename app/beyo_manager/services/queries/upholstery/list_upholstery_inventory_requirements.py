"""Query: the requirements behind one of an inventory's quantity buckets.

The inventory detail screen shows stored / ordered / in need / in use / total used. Tapping
in need, in use or total used opens the list of requirements that make up that number, so one
row per **requirement** (not per task: an item on two tasks must not count twice, and the
row amounts must add up to the bucket).

Bucket → requirement states (what each helper in ``_inventory_mutations`` counts):

- in need: ``available`` + ``needs_ordering`` + ``ordered``
- in use: ``in_use``
- total used: ``completed``

Each row carries the requirement, its item (+ first images) and the task it belongs to now:
the item's unfinished task when there is one, else its most recently created task.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.orm import selectinload

from beyo_manager.domain.images.enums import ImageLinkEntityTypeEnum
from beyo_manager.domain.images.serializers import serialize_image, serialize_image_light
from beyo_manager.domain.items.enums import ItemUpholsteryRequirementStateEnum
from beyo_manager.domain.tasks.enums import TaskStateEnum
from beyo_manager.domain.tasks.serializers import serialize_item, serialize_task
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.validation import ValidationError
from beyo_manager.models.tables.images.image import Image
from beyo_manager.models.tables.images.image_link import ImageLink
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.items.item_upholstery_requirement import (
    ItemUpholsteryRequirement as Req,
)
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.upholstery.upholstery_inventory import UpholsteryInventory
from beyo_manager.services.context import ServiceContext

DEFAULT_LIMIT = 50
MAX_LIMIT = 100

_UNFINISHED_TASK_STATES = frozenset(
    {
        TaskStateEnum.PENDING,
        TaskStateEnum.ASSIGNED,
        TaskStateEnum.WORKING,
        TaskStateEnum.STALLED,
    }
)


def _parse_states(raw: str | None) -> list[ItemUpholsteryRequirementStateEnum]:
    values = [part.strip() for part in (raw or "").split(",") if part.strip()]
    if not values:
        raise ValidationError("states is required.")
    try:
        return [ItemUpholsteryRequirementStateEnum(value) for value in values]
    except ValueError as exc:
        raise ValidationError(f"Unknown requirement state in {raw!r}.") from exc


async def list_upholstery_inventory_requirements(ctx: ServiceContext) -> dict:
    inventory_id = ctx.incoming_data["client_id"]
    states = _parse_states(ctx.query_params.get("states"))
    limit = max(1, min(int(ctx.query_params.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, int(ctx.query_params.get("offset") or 0))

    inventory = (
        await ctx.session.execute(
            select(UpholsteryInventory).where(
                UpholsteryInventory.workspace_id == ctx.workspace_id,
                UpholsteryInventory.client_id == inventory_id,
                UpholsteryInventory.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if inventory is None:
        raise NotFound("UpholsteryInventory not found.")

    base_where = (
        Req.workspace_id == ctx.workspace_id,
        Req.upholstery_inventory_id == inventory_id,
        Req.is_deleted.is_(False),
        Req.state.in_(states),
    )

    total_count, total_meters = (
        await ctx.session.execute(
            select(func.count(Req.client_id), func.coalesce(func.sum(Req.amount_meters), 0)).where(
                *base_where
            )
        )
    ).one()

    only_completed = states == [ItemUpholsteryRequirementStateEnum.COMPLETED]
    order_by = (
        [Req.completed_at.desc().nulls_last(), Req.client_id.desc()]
        if only_completed
        else [Req.created_at.asc(), Req.client_id.asc()]
    )
    rows = (
        await ctx.session.execute(
            select(Req, ItemUpholstery.item_id)
            .join(ItemUpholstery, ItemUpholstery.client_id == Req.item_upholstery_id)
            .where(*base_where)
            .order_by(*order_by)
            .offset(offset)
            .limit(limit + 1)
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    item_ids = sorted({item_id for _, item_id in rows})
    items = {}
    images: dict[str, list] = {}
    task_by_item: dict[str, Task] = {}
    if item_ids:
        items = {
            item.client_id: item
            for item in (
                await ctx.session.execute(
                    select(Item).where(
                        Item.workspace_id == ctx.workspace_id, Item.client_id.in_(item_ids)
                    )
                )
            ).scalars()
        }
        for image, item_id in (
            await ctx.session.execute(
                select(Image, ImageLink.entity_client_id)
                .join(
                    ImageLink,
                    and_(
                        ImageLink.image_id == Image.client_id,
                        ImageLink.entity_type == ImageLinkEntityTypeEnum.ITEM,
                        ImageLink.entity_client_id.in_(item_ids),
                    ),
                )
                .where(Image.deleted_at.is_(None))
                .order_by(ImageLink.entity_client_id, ImageLink.display_order.asc())
                # serialize_image reads image.last_event: a lazy load here is a 500 on async.
                .options(selectinload(Image.last_event))
            )
        ).all():
            bucket = images.setdefault(item_id, [])
            if len(bucket) < 3:
                bucket.append(serialize_image(image) if not bucket else serialize_image_light(image))

        linked = (
            await ctx.session.execute(
                select(TaskItem.item_id, Task)
                .join(Task, Task.client_id == TaskItem.task_id)
                .where(
                    TaskItem.workspace_id == ctx.workspace_id,
                    TaskItem.item_id.in_(item_ids),
                    TaskItem.removed_at.is_(None),
                    Task.is_deleted.is_(False),
                )
                .order_by(Task.created_at.desc(), Task.client_id.desc())
            )
        ).all()
        for item_id, task in linked:
            current = task_by_item.get(item_id)
            if current is None or (
                task.state in _UNFINISHED_TASK_STATES
                and current.state not in _UNFINISHED_TASK_STATES
            ):
                task_by_item[item_id] = task

    payload = []
    for requirement, item_id in rows:
        task = task_by_item.get(item_id)
        payload.append(
            {
                "requirement": {
                    "client_id": requirement.client_id,
                    "item_upholstery_id": requirement.item_upholstery_id,
                    "state": requirement.state.value,
                    "amount_meters": _decimal_str(requirement.amount_meters),
                    "created_at": _iso(requirement.created_at),
                    "completed_at": _iso(requirement.completed_at),
                },
                "task": serialize_task(task) if task is not None else None,
                "primary_item": serialize_item(items.get(item_id)),
                "item_images": images.get(item_id, []),
            }
        )

    return {
        "requirements_pagination": {
            "items": payload,
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
        },
        "total_count": int(total_count),
        "total_meters": _decimal_str(Decimal(total_meters)),
    }


def _decimal_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None
