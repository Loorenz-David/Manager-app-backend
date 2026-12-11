"""GET /api/v1/session-manager/items/search — contract v2 §5.1 (TRANSITIONAL).

Item discovery for Session Manager until Central Domain supplies items. Deleting this
surface is this package, its router and one `register_v1_routers` line; nothing in the
photographer-activity surface imports from here.

Matching is by prefix, ignoring case (owner decision D14): `ILIKE 'value%'` with `%`, `_`
and `\\` in the value matched literally.
"""

from __future__ import annotations

from sqlalchemy import or_, select

from beyo_manager.domain.images.enums import ImageLinkEntityTypeEnum
from beyo_manager.domain.images.serializers import _resolve_image_url
from beyo_manager.errors.validation import ValidationError
from beyo_manager.models.tables.images.image import Image
from beyo_manager.models.tables.images.image_link import ImageLink
from beyo_manager.models.tables.items.item import Item
from beyo_manager.models.tables.items.item_category import ItemCategory
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.upholstery.upholstery import Upholstery
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.session_manager.auth import authenticate_session_manager

MIN_LENGTH = 3
MAX_LENGTH = 128
LIMIT = 10

# Lower is better.
_KIND_RANK = {"exact": 0, "case_insensitive": 1, "prefix": 2}
_PARAMS = (("sku", ("sku",)), ("articleNumber", ("articleNumber",)), ("q", ("sku", "articleNumber")))


def _parse(incoming: dict) -> tuple[str, tuple[str, ...]]:
    given = [(name, fields) for name, fields in _PARAMS if incoming.get(name) is not None]
    if len(given) != 1:
        raise ValidationError("INVALID_REQUEST: send exactly one of sku, articleNumber or q.")
    name, fields = given[0]
    value = incoming[name]
    if not isinstance(value, str):
        raise ValidationError(f"INVALID_REQUEST: {name} must be a string.")
    value = value.strip()
    if not MIN_LENGTH <= len(value) <= MAX_LENGTH:
        raise ValidationError(
            f"INVALID_REQUEST: {name} must be {MIN_LENGTH} to {MAX_LENGTH} characters after trimming."
        )
    return value, fields


def _like_prefix(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _match_kind(stored: str | None, value: str) -> str | None:
    if stored is None:
        return None
    if stored == value:
        return "exact"
    if stored.lower() == value.lower():
        return "case_insensitive"
    if stored.lower().startswith(value.lower()):
        return "prefix"
    return None


def _best_match(sku: str | None, article_number: str | None, value: str, fields: tuple[str, ...]):
    """(rank tuple, field, kind) of the item's best-matching field; ties prefer sku."""
    candidates = []
    for field in fields:
        stored = sku if field == "sku" else article_number
        kind = _match_kind(stored, value)
        if kind is not None:
            candidates.append(((_KIND_RANK[kind], len(stored), stored), field, kind))
    return min(candidates, key=lambda c: c[0]) if candidates else None


async def search_items_for_session_manager(ctx: ServiceContext) -> dict:
    ctx = await authenticate_session_manager(ctx)
    value, fields = _parse(ctx.incoming_data)
    pattern = _like_prefix(value)
    columns = {"sku": Item.sku, "articleNumber": Item.article_number}

    rows = (
        await ctx.session.execute(
            select(Item.client_id, Item.sku, Item.article_number).where(
                Item.workspace_id == ctx.workspace_id,
                Item.is_deleted.is_(False),
                or_(*(columns[field].ilike(pattern, escape="\\") for field in fields)),
            )
        )
    ).all()
    ranked = []
    for client_id, sku, article_number in rows:
        best = _best_match(sku, article_number, value, fields)
        if best is not None:  # ILIKE and Python lower() agree on all but exotic Unicode
            ranked.append((best[0], client_id, best[1], best[2]))
    ranked.sort(key=lambda r: (r[0], r[1]))
    page = ranked[:LIMIT]

    item_ids = [client_id for _, client_id, _, _ in page]
    items = {
        item.client_id: item
        for item in (await ctx.session.scalars(select(Item).where(Item.client_id.in_(item_ids)))).all()
    }
    categories = await _categories(ctx, [item.item_category_id for item in items.values()])
    upholstery = await _current_upholstery(ctx, item_ids)
    previews = await _preview_images(ctx, item_ids)

    payload = []
    for _, client_id, field, kind in page:
        item = items[client_id]
        category = categories.get(item.item_category_id)
        payload.append(
            {
                "itemId": item.client_id,
                "sku": item.sku,
                "articleNumber": item.article_number,
                "itemType": (
                    {
                        "id": category.client_id,
                        "name": category.name,
                        "majorCategory": category.major_category.value,
                    }
                    if category is not None
                    else None
                ),
                "upholstery": upholstery.get(client_id),
                "canHaveUpholstery": bool(item.can_have_upholstery),
                "previewImage": previews.get(client_id),
                "match": {"field": field, "kind": kind},
            }
        )
    return {"items": payload, "truncated": len(ranked) > LIMIT}


async def _categories(ctx: ServiceContext, category_ids: list[str | None]) -> dict[str, ItemCategory]:
    ids = {category_id for category_id in category_ids if category_id}
    if not ids:
        return {}
    rows = await ctx.session.scalars(
        select(ItemCategory).where(
            ItemCategory.workspace_id == ctx.workspace_id, ItemCategory.client_id.in_(ids)
        )
    )
    return {category.client_id: category for category in rows.all()}


async def _current_upholstery(ctx: ServiceContext, item_ids: list[str]) -> dict[str, dict]:
    """The most recent live `item_upholsteries` row per item, snapshot first, catalog
    fallback — the same preference as `serialize_upholstery`."""
    if not item_ids:
        return {}
    rows = (
        await ctx.session.execute(
            select(ItemUpholstery, Upholstery.image_url, Upholstery.name, Upholstery.code)
            .outerjoin(
                Upholstery,
                (Upholstery.workspace_id == ctx.workspace_id)
                & (Upholstery.client_id == ItemUpholstery.upholstery_id)
                & Upholstery.is_deleted.is_(False),
            )
            .where(
                ItemUpholstery.workspace_id == ctx.workspace_id,
                ItemUpholstery.item_id.in_(item_ids),
                ItemUpholstery.is_deleted.is_(False),
            )
            .order_by(ItemUpholstery.created_at.desc(), ItemUpholstery.client_id.desc())
        )
    ).all()
    current: dict[str, dict] = {}
    for row, image_url, catalog_name, catalog_code in rows:
        if row.item_id in current:
            continue
        current[row.item_id] = {
            "name": row.name if row.name is not None else catalog_name,
            "code": row.code if row.code is not None else catalog_code,
            "imageUrl": image_url,
            "source": row.source.value,
        }
    return current


async def _preview_images(ctx: ServiceContext, item_ids: list[str]) -> dict[str, dict]:
    """The first ITEM image by `display_order` — the established preview."""
    if not item_ids:
        return {}
    rows = (
        await ctx.session.execute(
            select(Image, ImageLink.entity_client_id)
            .join(ImageLink, ImageLink.image_id == Image.client_id)
            .where(
                ImageLink.entity_type == ImageLinkEntityTypeEnum.ITEM,
                ImageLink.entity_client_id.in_(item_ids),
                Image.deleted_at.is_(None),
            )
            .order_by(ImageLink.entity_client_id, ImageLink.display_order.asc(), ImageLink.created_at.asc())
        )
    ).all()
    previews: dict[str, dict] = {}
    for image, item_id in rows:
        if item_id in previews:
            continue
        previews[item_id] = {
            "url": _resolve_image_url(image.image_url, is_public=bool(image.is_public)),
            "widthPx": image.width_px,
            "heightPx": image.height_px,
        }
    return previews
