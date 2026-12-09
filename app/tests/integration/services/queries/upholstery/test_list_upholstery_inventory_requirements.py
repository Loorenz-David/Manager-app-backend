"""The rows behind an inventory bucket: one per requirement, summing to the bucket."""

from decimal import Decimal
from uuid import uuid4

import pytest

from beyo_manager.domain.items.enums import (
    ItemStateEnum,
    ItemUpholsteryRequirementSourceEnum,
    ItemUpholsteryRequirementStateEnum as S,
    ItemUpholsterySourceEnum,
)
from beyo_manager.domain.tasks.enums import TaskItemRoleEnum, TaskStateEnum, TaskTypeEnum
from beyo_manager.domain.upholstery.enums import UpholsteryInventoryConditionEnum
from beyo_manager.errors.validation import ValidationError
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.items.item_upholstery_requirement import (
    ItemUpholsteryRequirement,
)
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.upholstery.upholstery import Upholstery
from beyo_manager.models.tables.upholstery.upholstery_inventory import UpholsteryInventory
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.workspaces.workspace import Workspace
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.upholstery.list_upholstery_inventory_requirements import (
    list_upholstery_inventory_requirements,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _seed(db_session):
    sfx = uuid4().hex[:10]
    user = User(
        client_id=f"usr_{sfx}", username=f"bkt-{sfx}", email=f"bkt-{sfx}@example.com",
        password="hashed",
    )
    ws = Workspace(client_id=f"ws_{sfx}", name=f"Bucket {sfx}")
    db_session.add_all([user, ws])
    await db_session.flush()
    uph = Upholstery(client_id=f"uph_{sfx}", workspace_id=ws.client_id, name="Tyg", code="C")
    inv = UpholsteryInventory(
        client_id=f"uin_{sfx}", workspace_id=ws.client_id, upholstery_id=uph.client_id,
        current_stored_amount_meters=Decimal("0"),
        inventory_condition=UpholsteryInventoryConditionEnum.OUT_OF_STOCK,
    )
    db_session.add_all([uph, inv])
    await db_session.flush()
    return ws, user, inv, uph, sfx


async def _requirement(db_session, ws, user, inv, uph, key, state, amount, task_states):
    item = Item(
        client_id=f"itm_{key}", workspace_id=ws.client_id, article_number=f"A-{key}",
        state=ItemStateEnum.PENDING, quantity=1,
    )
    db_session.add(item)
    await db_session.flush()
    for index, task_state in enumerate(task_states):
        task = Task(
            client_id=f"tsk_{key}_{index}", workspace_id=ws.client_id,
            task_scalar_id=abs(hash(f"{key}{index}")) % 10_000_000,
            task_type=TaskTypeEnum.INTERNAL, state=task_state, created_by_id=user.client_id,
        )
        db_session.add(task)
        await db_session.flush()
        db_session.add(
            TaskItem(
                client_id=f"tim_{key}_{index}", workspace_id=ws.client_id,
                task_id=task.client_id, item_id=item.client_id,
                role=TaskItemRoleEnum.PRIMARY, created_by_id=user.client_id,
            )
        )
    iup = ItemUpholstery(
        client_id=f"iup_{key}", workspace_id=ws.client_id, item_id=item.client_id,
        upholstery_id=uph.client_id, amount_meters=amount,
        source=ItemUpholsterySourceEnum.INTERNAL, created_by_id=user.client_id,
    )
    db_session.add(iup)
    await db_session.flush()
    req = ItemUpholsteryRequirement(
        client_id=f"iur_{key}", workspace_id=ws.client_id, item_upholstery_id=iup.client_id,
        upholstery_inventory_id=inv.client_id, amount_meters=amount,
        source=ItemUpholsteryRequirementSourceEnum.INVENTORY, state=state,
        created_by_id=user.client_id,
    )
    db_session.add(req)
    await db_session.flush()
    return req


def _ctx(db_session, ws, user, inv, states, **params):
    return ServiceContext(
        identity={"workspace_id": ws.client_id, "user_id": user.client_id, "role_name": "manager"},
        incoming_data={"client_id": inv.client_id},
        query_params={"states": states, **params},
        session=db_session,
    )


async def test_in_need_rows_sum_to_the_bucket_one_row_per_requirement(db_session):
    ws, user, inv, uph, sfx = await _seed(db_session)
    a = await _requirement(
        db_session, ws, user, inv, uph, f"{sfx}a", S.AVAILABLE, Decimal("2.500"),
        # an item on a finished and an unfinished task: one row, the unfinished task
        [TaskStateEnum.READY, TaskStateEnum.WORKING],
    )
    b = await _requirement(
        db_session, ws, user, inv, uph, f"{sfx}b", S.NEEDS_ORDERING, Decimal("3.5"),
        [TaskStateEnum.PENDING],
    )
    await _requirement(
        db_session, ws, user, inv, uph, f"{sfx}c", S.COMPLETED, Decimal("4"),
        [TaskStateEnum.READY],
    )

    out = await list_upholstery_inventory_requirements(
        _ctx(db_session, ws, user, inv, "available,needs_ordering,ordered")
    )

    rows = out["requirements_pagination"]["items"]
    assert [row["requirement"]["client_id"] for row in rows] == [a.client_id, b.client_id]
    assert out["total_count"] == 2
    assert out["total_meters"] == "6"
    assert rows[0]["task"]["state"] == "working"
    assert rows[0]["requirement"]["amount_meters"] == "2.5"
    assert rows[1]["primary_item"]["article_number"] == f"A-{sfx}b"


async def test_used_bucket_lists_completed(db_session):
    ws, user, inv, uph, sfx = await _seed(db_session)
    done = await _requirement(
        db_session, ws, user, inv, uph, f"{sfx}d", S.COMPLETED, Decimal("1"),
        [TaskStateEnum.READY],
    )

    out = await list_upholstery_inventory_requirements(
        _ctx(db_session, ws, user, inv, "completed")
    )

    assert [r["requirement"]["client_id"] for r in out["requirements_pagination"]["items"]] == [
        done.client_id
    ]
    assert out["total_meters"] == "1"


async def test_unknown_state_is_refused(db_session):
    ws, user, inv, _, _ = await _seed(db_session)
    with pytest.raises(ValidationError):
        await list_upholstery_inventory_requirements(_ctx(db_session, ws, user, inv, "bogus"))


async def test_order_list_filters_by_inventory(db_session):
    from beyo_manager.domain.upholstery.enums import UpholsteryOrderStateEnum
    from beyo_manager.models.tables.upholstery.upholstery_order import UpholsteryOrder
    from beyo_manager.services.queries.upholstery.upholstery_orders_query import (
        list_upholstery_orders,
    )

    ws, user, inv, _, sfx = await _seed(db_session)
    other_uph = Upholstery(client_id=f"uph_{sfx}o", workspace_id=ws.client_id, name="Other")
    other_inv = UpholsteryInventory(
        client_id=f"uin_{sfx}o", workspace_id=ws.client_id, upholstery_id=other_uph.client_id,
        inventory_condition=UpholsteryInventoryConditionEnum.OUT_OF_STOCK,
    )
    db_session.add_all([other_uph, other_inv])
    await db_session.flush()
    mine = UpholsteryOrder(
        client_id=f"uor_{sfx}a", workspace_id=ws.client_id,
        upholstery_inventory_id=inv.client_id, order_amount_meters=Decimal("2.5"),
        state=UpholsteryOrderStateEnum.ORDERED,
    )
    theirs = UpholsteryOrder(
        client_id=f"uor_{sfx}b", workspace_id=ws.client_id,
        upholstery_inventory_id=other_inv.client_id, order_amount_meters=Decimal("1"),
        state=UpholsteryOrderStateEnum.ORDERED,
    )
    db_session.add_all([mine, theirs])
    await db_session.flush()

    out = await list_upholstery_orders(
        ServiceContext(
            identity={"workspace_id": ws.client_id, "user_id": user.client_id, "role_name": "manager"},
            incoming_data={},
            query_params={
                "limit": 50, "offset": 0, "states": "ordered,partially_received",
                "upholstery_inventory_ids": inv.client_id,
            },
            session=db_session,
        )
    )

    assert [row["client_id"] for row in out["orders_pagination"]["items"]] == [mine.client_id]


async def test_item_photo_with_an_upload_event_serializes(db_session):
    """Prod 500 (2026-12-09): ``serialize_image`` reads ``image.last_event``; without an eager
    load that is a lazy load on an async session (MissingGreenlet). Real item photos all have
    an upload event, so every bucket with a photographed item failed."""
    from beyo_manager.domain.images.enums import (
        ImageEventTypeEnum,
        ImageLinkEntityTypeEnum,
        ImageSourceTypeEnum,
        ImageStorageProviderEnum,
    )
    from beyo_manager.models.tables.images.image import Image
    from beyo_manager.models.tables.images.image_event import ImageEvent
    from beyo_manager.models.tables.images.image_link import ImageLink

    ws, user, inv, uph, sfx = await _seed(db_session)
    req = await _requirement(
        db_session, ws, user, inv, uph, f"{sfx}p", S.AVAILABLE, Decimal("2"),
        [TaskStateEnum.WORKING],
    )
    image = Image(
        client_id=f"img_{sfx}", image_url="https://images.example/chair.jpg",
        storage_provider=ImageStorageProviderEnum.EXTERNAL,
        source_type=ImageSourceTypeEnum.EXTERNAL_URL, created_by_id=user.client_id,
    )
    db_session.add(image)
    await db_session.flush()
    event = ImageEvent(
        client_id=f"iev_{sfx}", image_id=image.client_id,
        type=ImageEventTypeEnum.UPLOAD_ITEM_IMAGE, created_by_id=user.client_id,
    )
    db_session.add(event)
    await db_session.flush()
    image.last_event_id = event.client_id
    db_session.add(
        ImageLink(
            client_id=f"iml_{sfx}", image_id=image.client_id,
            entity_type=ImageLinkEntityTypeEnum.ITEM, entity_client_id=f"itm_{sfx}p",
            display_order=0,
        )
    )
    await db_session.flush()
    db_session.expunge_all()  # as in a real request: nothing already loaded

    out = await list_upholstery_inventory_requirements(
        _ctx(db_session, ws, user, inv, "available,needs_ordering,ordered")
    )

    row = out["requirements_pagination"]["items"][0]
    assert row["requirement"]["client_id"] == req.client_id
    assert row["item_images"][0]["client_id"] == image.client_id
    assert row["item_images"][0]["last_event"]["client_id"] == event.client_id
