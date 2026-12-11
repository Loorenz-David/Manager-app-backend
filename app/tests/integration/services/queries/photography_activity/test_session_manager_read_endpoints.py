"""Session Manager integration, stage 1: key auth and the four read-only endpoints.

Contract: docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md
§3 (auth), §4.1 (ItemRef), §5.1 (search), §5.2 (workers), §5.3 (pause reasons), §5.4 (status).
Every test seeds its own workspace and asserts only on it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from beyo_manager.config import settings
from beyo_manager.domain.images.enums import (
    ImageLinkEntityTypeEnum,
    ImageSourceTypeEnum,
    ImageStorageProviderEnum,
)
from beyo_manager.domain.items.enums import ItemMajorCategoryEnum, ItemUpholsterySourceEnum
from beyo_manager.domain.pause_reasons.enums import PauseTypeEnum
from beyo_manager.domain.roles.enums import RoleNameEnum
from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
from beyo_manager.domain.tasks.enums import TaskItemRoleEnum, TaskStateEnum, TaskTypeEnum
from beyo_manager.errors.not_found import NotFound
from beyo_manager.errors.permissions import SessionManagerAuthError
from beyo_manager.errors.validation import ConflictError, ValidationError
from beyo_manager.models.tables.images.image import Image
from beyo_manager.models.tables.images.image_link import ImageLink
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.items.item_category import ItemCategory
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
from beyo_manager.models.tables.pause_reasons.pause_reason_user_link import PauseReasonUserLink
from beyo_manager.models.tables.pause_reasons.pause_reason_working_section_link import (
    PauseReasonWorkingSectionLink,
)
from beyo_manager.models.tables.roles.workspace_role import WorkspaceRole
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.tasks.task_step import TaskStep
from beyo_manager.models.tables.users.user import User
from beyo_manager.models.tables.working_sections.working_section import WorkingSection
from beyo_manager.models.tables.working_sections.working_section_membership import (
    WorkingSectionMembership,
)
from beyo_manager.models.tables.workspaces.workspace import Workspace
from beyo_manager.models.tables.workspaces.workspace_membership import WorkspaceMembership
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.photography_activity._common import PhotographySectionUnresolved
from beyo_manager.services.queries.photography_activity.get_photography_item_status import (
    get_photography_item_status,
)
from beyo_manager.services.queries.photography_activity.list_photographers import list_photographers
from beyo_manager.services.queries.photography_activity.list_photography_pause_reasons import (
    list_photography_pause_reasons,
)
from beyo_manager.services.queries.session_manager.search_items import (
    search_items_for_session_manager,
)
from tests.fixtures.phase2_row_factories import adopt_or_create_role

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

KEY = "sm-test-key"
NOW = datetime.now(timezone.utc)


# --------------------------------------------------------------------------- seeding


class World:
    def __init__(self, workspace, admin, photography, other_section):
        self.workspace = workspace
        self.admin = admin
        self.photography = photography
        self.other_section = other_section

    @property
    def ws(self) -> str:
        return self.workspace.client_id


async def _world(db_session, monkeypatch, *, with_photography: bool = True) -> World:
    suffix = uuid4().hex[:8]
    admin = User(username=f"adm-{suffix}", email=f"adm-{suffix}@example.com", password="x")
    workspace = Workspace(name=f"sm-{suffix}")
    db_session.add_all([admin, workspace])
    await db_session.flush()
    photography = None
    if with_photography:
        photography = WorkingSection(workspace_id=workspace.client_id, name=" Photography ", created_by_id=admin.client_id)
        db_session.add(photography)
    other = WorkingSection(workspace_id=workspace.client_id, name="restoration", created_by_id=admin.client_id)
    db_session.add(other)
    await db_session.flush()
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", KEY)
    monkeypatch.setattr(settings, "session_manager_workspace_id", workspace.client_id)
    return World(workspace, admin, photography, other)


async def _member(db_session, world: World, username: str, *, active=True, sections=(), removed_sections=()):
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


async def _item(db_session, world: World, *, sku=None, article_number=None, deleted=False, **extra) -> Item:
    item = Item(workspace_id=world.ws, sku=sku, article_number=article_number, is_deleted=deleted, **extra)
    db_session.add(item)
    await db_session.flush()
    return item


async def _task(db_session, world: World, item: Item, state: TaskStateEnum, *, created_at=None) -> Task:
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


async def _step(db_session, world: World, task: Task, section, state: TaskStepStateEnum) -> TaskStep:
    step = TaskStep(
        workspace_id=world.ws, task_id=task.client_id, working_section_id=section.client_id,
        working_section_name_snapshot=section.name, state=state, created_by_id=world.admin.client_id,
    )
    db_session.add(step)
    await db_session.flush()
    return step


def _ctx(db_session, key: str | None = KEY, **incoming) -> ServiceContext:
    headers = {} if key is None else {"x-api-key": key}
    return ServiceContext(identity={}, incoming_data={"headers": headers, **incoming}, session=db_session)


async def _search(db_session, **params) -> dict:
    # The router always forwards all three keys, None when absent.
    params = {"sku": None, "articleNumber": None, "q": None, **params}
    return await search_items_for_session_manager(_ctx(db_session, **params))


def _skus(result: dict) -> list:
    return [row["sku"] for row in result["items"]]


# --------------------------------------------------------------------------- auth (§3)


@pytest.mark.parametrize("key", [None, "wrong-key"], ids=["missing", "wrong"])
async def test_auth_refuses_missing_or_wrong_key_with_the_identical_401(db_session, monkeypatch, key):
    await _world(db_session, monkeypatch)
    with pytest.raises(SessionManagerAuthError) as refused:
        await list_photographers(_ctx(db_session, key=key))
    assert refused.value.http_status == 401
    assert str(refused.value) == "Unauthorized."


async def test_auth_refuses_when_the_key_is_not_configured(db_session, monkeypatch):
    await _world(db_session, monkeypatch)
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", None)
    with pytest.raises(SessionManagerAuthError):
        await list_photographers(_ctx(db_session, key=""))


async def test_auth_refuses_an_unknown_configured_workspace(db_session, monkeypatch):
    await _world(db_session, monkeypatch)
    monkeypatch.setattr(settings, "session_manager_workspace_id", f"ws_{uuid4().hex}")
    with pytest.raises(SessionManagerAuthError):
        await list_photographers(_ctx(db_session))


async def test_auth_the_scanner_key_does_not_unlock_session_manager(db_session, monkeypatch):
    await _world(db_session, monkeypatch)
    monkeypatch.setattr(settings, "manager_api_key_to_location_tracker_app", "scanner-key")
    with pytest.raises(SessionManagerAuthError):
        await list_photographers(_ctx(db_session, key="scanner-key"))


# --------------------------------------------------------------------------- search (§5.1)


async def test_search_orders_exact_then_case_then_prefix_and_is_a_prefix_not_a_substring(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    await _item(db_session, world, sku="AB-1001")
    await _item(db_session, world, sku="ab-100")
    await _item(db_session, world, sku="AB-100")
    await _item(db_session, world, sku="XAB-100")
    await _item(db_session, world, sku="AB-10000")

    # Lowercase query: the exact match sorts *after* its case twin in plain string
    # order, so only the kind rank can put it first.
    result = await _search(db_session, sku="ab-100")

    assert _skus(result) == ["ab-100", "AB-100", "AB-1001", "AB-10000"]
    assert [row["match"]["kind"] for row in result["items"]] == ["exact", "case_insensitive", "prefix", "prefix"]
    assert result["truncated"] is False


async def test_search_matches_percent_and_underscore_literally(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    await _item(db_session, world, sku="AB_1-x")
    await _item(db_session, world, sku="ABC1-x")
    await _item(db_session, world, sku="Z%9-x")
    await _item(db_session, world, sku="ZQ9-x")

    assert _skus(await _search(db_session, sku="AB_1")) == ["AB_1-x"]
    assert _skus(await _search(db_session, sku="Z%9")) == ["Z%9-x"]


async def test_search_caps_at_ten_and_says_it_truncated(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    for index in range(11):
        await _item(db_session, world, sku=f"TRN-{index:02d}")

    result = await _search(db_session, sku="trn-")

    assert _skus(result) == [f"TRN-{index:02d}" for index in range(10)]
    assert result["truncated"] is True


async def test_search_q_matches_either_field_and_reports_the_matching_field(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    by_sku = await _item(db_session, world, sku="QQ-500")
    by_article = await _item(db_session, world, sku="unrelated-1", article_number="QQ-500A")

    result = await _search(db_session, q="qq-500")

    assert [row["itemId"] for row in result["items"]] == [by_sku.client_id, by_article.client_id]
    assert [row["match"] for row in result["items"]] == [
        {"field": "sku", "kind": "case_insensitive"},
        {"field": "articleNumber", "kind": "prefix"},
    ]


async def test_search_excludes_deleted_items_and_other_workspaces(db_session, monkeypatch):
    other = await _world(db_session, monkeypatch)
    await _item(db_session, other, sku="DEL-1")
    world = await _world(db_session, monkeypatch)
    await _item(db_session, world, sku="DEL-2", deleted=True)
    live = await _item(db_session, world, sku="DEL-3")

    result = await _search(db_session, sku="DEL-")

    assert [row["itemId"] for row in result["items"]] == [live.client_id]


async def test_search_with_no_match_is_an_empty_list(db_session, monkeypatch):
    await _world(db_session, monkeypatch)
    assert await _search(db_session, articleNumber="NOPE-404") == {"items": [], "truncated": False}


@pytest.mark.parametrize(
    "params",
    [{}, {"sku": "AB-1", "q": "AB-1"}, {"sku": "AB"}, {"q": "  ab  "}, {"articleNumber": "x" * 129}],
    ids=["none", "two", "too-short", "short-after-trim", "too-long"],
)
async def test_search_refuses_bad_parameters_with_invalid_request(db_session, monkeypatch, params):
    await _world(db_session, monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await _search(db_session, **params)
    assert str(refused.value).startswith("INVALID_REQUEST: ")


async def test_search_returns_type_upholstery_and_the_first_image(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    category = ItemCategory(workspace_id=world.ws, name=f"Armchair-{uuid4().hex[:6]}", major_category=ItemMajorCategoryEnum.SEAT)
    db_session.add(category)
    await db_session.flush()
    item = await _item(db_session, world, sku="FULL-1", article_number="A-1", item_category_id=category.client_id)
    db_session.add_all([
        ItemUpholstery(workspace_id=world.ws, item_id=item.client_id, name="Old", code="O-1",
                       source=ItemUpholsterySourceEnum.INTERNAL, created_at=NOW - timedelta(days=1)),
        ItemUpholstery(workspace_id=world.ws, item_id=item.client_id, name="Velvet Moss", code="VM-22",
                       source=ItemUpholsterySourceEnum.CUSTOMER, created_at=NOW),
    ])
    second = Image(image_url="https://img.example/second.jpg", storage_provider=ImageStorageProviderEnum.EXTERNAL,
                   source_type=ImageSourceTypeEnum.EXTERNAL_URL, created_by_id=world.admin.client_id,
                   width_px=10, height_px=10)
    first = Image(image_url="https://img.example/first.jpg", storage_provider=ImageStorageProviderEnum.EXTERNAL,
                  source_type=ImageSourceTypeEnum.EXTERNAL_URL, created_by_id=world.admin.client_id,
                  width_px=1600, height_px=1200)
    db_session.add_all([second, first])
    await db_session.flush()
    db_session.add_all([
        ImageLink(image_id=second.client_id, entity_type=ImageLinkEntityTypeEnum.ITEM, entity_client_id=item.client_id, display_order=2),
        ImageLink(image_id=first.client_id, entity_type=ImageLinkEntityTypeEnum.ITEM, entity_client_id=item.client_id, display_order=1),
    ])
    bare = await _item(db_session, world, sku="FULL-2", can_have_upholstery=False)
    await db_session.flush()

    rows = {row["itemId"]: row for row in (await _search(db_session, sku="FULL-"))["items"]}

    assert rows[item.client_id] == {
        "itemId": item.client_id,
        "sku": "FULL-1",
        "articleNumber": "A-1",
        "itemType": {"id": category.client_id, "name": category.name, "majorCategory": "seat"},
        "upholstery": {"name": "Velvet Moss", "code": "VM-22", "imageUrl": None, "source": "customer"},
        "canHaveUpholstery": True,
        "previewImage": {"url": "https://img.example/first.jpg", "widthPx": 1600, "heightPx": 1200},
        "match": {"field": "sku", "kind": "prefix"},
    }
    assert rows[bare.client_id]["itemType"] is None
    assert rows[bare.client_id]["upholstery"] is None
    assert rows[bare.client_id]["canHaveUpholstery"] is False
    assert rows[bare.client_id]["previewImage"] is None


# --------------------------------------------------------------------------- workers (§5.2)


async def test_workers_lists_only_active_current_photographers_by_username(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    tag = uuid4().hex[:6]
    zoe = await _member(db_session, world, f"zoe-{tag}", sections=[world.photography])
    ana = await _member(db_session, world, f"ana-{tag}", sections=[world.photography, world.other_section])
    await _member(db_session, world, f"inactive-{tag}", active=False, sections=[world.photography])
    await _member(db_session, world, f"restorer-{tag}", sections=[world.other_section])
    await _member(db_session, world, f"former-{tag}", removed_sections=[world.photography])

    result = await list_photographers(_ctx(db_session))

    assert result == {"workers": [
        {"workerId": ana.client_id, "username": ana.username},
        {"workerId": zoe.client_id, "username": zoe.username},
    ]}


async def test_workers_fail_loudly_without_exactly_one_photography_section(db_session, monkeypatch):
    await _world(db_session, monkeypatch, with_photography=False)
    with pytest.raises(PhotographySectionUnresolved):
        await list_photographers(_ctx(db_session))


# --------------------------------------------------------------------------- pause reasons (§5.3)


async def test_pause_reasons_are_personal_live_and_eligible_for_photography_and_the_worker(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    tag = uuid4().hex[:6]
    ana = await _member(db_session, world, f"ana-{tag}", sections=[world.photography])
    ben = await _member(db_session, world, f"ben-{tag}", sections=[world.photography])

    def reason(name, pause_type=PauseTypeEnum.PERSONAL, deleted=False):
        row = PauseReason(workspace_id=world.ws, name=name, pause_type=pause_type, is_deleted=deleted,
                          created_by_id=world.admin.client_id)
        db_session.add(row)
        return row

    editing = reason("a-editing")
    reason("b-blocker", pause_type=PauseTypeEnum.BLOCKER)
    reason("c-deleted", deleted=True)
    restoration_only = reason("d-restoration-only")
    ana_only = reason("e-ana-only")
    photography_only = reason("f-photography-only")
    await db_session.flush()
    db_session.add_all([
        PauseReasonWorkingSectionLink(workspace_id=world.ws, pause_reason_id=restoration_only.client_id,
                                      working_section_id=world.other_section.client_id),
        PauseReasonUserLink(workspace_id=world.ws, pause_reason_id=ana_only.client_id, user_id=ana.client_id),
        PauseReasonWorkingSectionLink(workspace_id=world.ws, pause_reason_id=photography_only.client_id,
                                      working_section_id=world.photography.client_id),
    ])
    await db_session.flush()

    async def names(worker_id=None):
        result = await list_photography_pause_reasons(_ctx(db_session, worker_id=worker_id))
        return [row["name"] for row in result["pauseReasons"]]

    assert await names(ana.client_id) == ["a-editing", "e-ana-only", "f-photography-only"]
    assert await names(ben.client_id) == ["a-editing", "f-photography-only"]
    assert await names() == ["a-editing", "e-ana-only", "f-photography-only"]
    first = (await list_photography_pause_reasons(_ctx(db_session)))["pauseReasons"][0]
    assert first == {"pauseReasonId": editing.client_id, "name": "a-editing",
                     "requiresDescription": False, "imageUrl": None}


async def test_pause_reasons_for_an_unknown_worker_is_worker_not_found(db_session, monkeypatch):
    await _world(db_session, monkeypatch)
    with pytest.raises(NotFound) as refused:
        await list_photography_pause_reasons(_ctx(db_session, worker_id=f"usr_{uuid4().hex}"))
    assert str(refused.value).startswith("WORKER_NOT_FOUND: ")


# --------------------------------------------------------------------------- item status (§4.1, §5.4)


async def _status(db_session, **ref) -> dict:
    # The router always forwards all three keys, None when absent.
    ref = {"itemId": None, "articleNumber": None, "sku": None, **ref}
    return await get_photography_item_status(_ctx(db_session, **ref))


async def test_status_open_when_the_task_has_an_open_photography_step(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, sku="ST-OPEN")
    task = await _task(db_session, world, item, TaskStateEnum.WORKING)
    await _step(db_session, world, task, world.other_section, TaskStepStateEnum.WORKING)
    step = await _step(db_session, world, task, world.photography, TaskStepStateEnum.PAUSED)

    assert await _status(db_session, sku="ST-OPEN") == {
        "itemId": item.client_id,
        "photography": {"status": "open", "completedBefore": False, "photographyRef": step.client_id,
                        "stepState": "paused", "taskState": "working"},
    }


async def test_status_addable_for_a_ready_task_photographed_before(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, article_number="ST-READY")
    task = await _task(db_session, world, item, TaskStateEnum.READY)
    await _step(db_session, world, task, world.photography, TaskStepStateEnum.COMPLETED)

    assert (await _status(db_session, articleNumber="ST-READY"))["photography"] == {
        "status": "addable", "completedBefore": True, "photographyRef": None,
        "stepState": None, "taskState": "ready",
    }


@pytest.mark.parametrize("task_state", [None, TaskStateEnum.RESOLVED], ids=["no-task", "closed-task"])
async def test_status_unavailable_without_an_unfinished_task(db_session, monkeypatch, task_state):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, sku="ST-NONE")
    if task_state is not None:
        await _task(db_session, world, item, task_state)

    photography = (await _status(db_session, itemId=item.client_id))["photography"]

    assert photography["status"] == "unavailable"
    assert photography["taskState"] == (task_state.value if task_state else None)


async def test_status_picks_the_older_task_that_holds_the_open_photography_step(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, sku="ST-TWO")
    older = await _task(db_session, world, item, TaskStateEnum.READY, created_at=NOW - timedelta(days=30))
    older_step = await _step(db_session, world, older, world.photography, TaskStepStateEnum.PENDING)
    await _task(db_session, world, item, TaskStateEnum.WORKING, created_at=NOW)

    photography = (await _status(db_session, sku="ST-TWO"))["photography"]

    assert photography["photographyRef"] == older_step.client_id
    assert photography["taskState"] == "ready"


async def test_status_picks_the_newest_task_when_none_has_an_open_photography_step(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, sku="ST-NEW")
    await _task(db_session, world, item, TaskStateEnum.READY, created_at=NOW - timedelta(days=30))
    await _task(db_session, world, item, TaskStateEnum.WORKING, created_at=NOW)

    photography = (await _status(db_session, sku="ST-NEW"))["photography"]

    assert (photography["status"], photography["taskState"]) == ("addable", "working")


async def test_item_ref_fields_pointing_at_different_items_conflict(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    first = await _item(db_session, world, sku="REF-A")
    await _item(db_session, world, sku="REF-B")

    with pytest.raises(ConflictError) as refused:
        await _status(db_session, itemId=first.client_id, sku="REF-B")
    assert str(refused.value).startswith("ITEM_REF_CONFLICT: ")


async def test_item_ref_a_case_only_twin_is_ambiguous_unless_spelled_exactly(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    upper = await _item(db_session, world, sku="TWIN-1")
    await _item(db_session, world, sku="twin-1")

    with pytest.raises(ConflictError) as refused:
        await _status(db_session, sku="Twin-1")
    assert str(refused.value).startswith("ITEM_AMBIGUOUS: ")
    assert (await _status(db_session, sku="TWIN-1"))["itemId"] == upper.client_id


async def test_item_ref_a_field_that_matches_nothing_does_not_veto_one_that_does(db_session, monkeypatch):
    world = await _world(db_session, monkeypatch)
    item = await _item(db_session, world, sku="REF-OK")

    assert (await _status(db_session, itemId=item.client_id, sku="REF-RENAMED"))["itemId"] == item.client_id


@pytest.mark.parametrize(
    ("ref", "error", "code"),
    [
        ({"sku": "NOPE-1"}, NotFound, "ITEM_NOT_FOUND: "),
        ({}, ValidationError, "INVALID_REQUEST: "),
        ({"sku": "   "}, ValidationError, "INVALID_REQUEST: "),
    ],
    ids=["unknown", "empty-ref", "blank-ref"],
)
async def test_item_ref_refusals(db_session, monkeypatch, ref, error, code):
    world = await _world(db_session, monkeypatch)
    await _item(db_session, world, sku="NOPE-0", deleted=False)
    await _item(db_session, world, sku="NOPE-1", deleted=True)

    with pytest.raises(error) as refused:
        await _status(db_session, **ref)
    assert str(refused.value).startswith(code)
