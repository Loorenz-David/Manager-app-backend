"""Router: /api/v1/photography (inbound, for Session Manager — permanent).

The photographer-activity surface: Session Manager tells Manager what a photographer is
working on, and Manager records it through its existing step and time services (owner
decision D15: wrap, never reimplement). Key-authenticated by `X-API-KEY`
(`services/infra/session_manager/auth.py`), not by JWT. Query parameters are validated by
the services, so every refusal renders in the house envelope (contract v2 §2).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.models.database import get_db
from beyo_manager.routers.http.response import build_err, build_ok
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.photography_activity.get_photography_item_status import (
    get_photography_item_status,
)
from beyo_manager.services.queries.photography_activity.list_photographers import (
    list_photographers,
)
from beyo_manager.services.queries.photography_activity.list_photography_pause_reasons import (
    list_photography_pause_reasons,
)
from beyo_manager.services.run_service import run_service

router = APIRouter()


async def _respond(command, request: Request, session: AsyncSession, **incoming):
    ctx = ServiceContext(
        identity={},
        incoming_data={"headers": request.headers, **incoming},
        session=session,
    )
    outcome = await run_service(command, ctx)
    return build_err(outcome.error) if not outcome.success else build_ok(outcome.data)


@router.get("/workers")
async def route_list_photographers(request: Request, session: AsyncSession = Depends(get_db)):
    return await _respond(list_photographers, request, session)


@router.get("/pause-reasons")
async def route_list_photography_pause_reasons(
    request: Request,
    worker_id: str | None = Query(None, alias="workerId"),
    session: AsyncSession = Depends(get_db),
):
    return await _respond(list_photography_pause_reasons, request, session, worker_id=worker_id)


@router.get("/items/status")
async def route_get_photography_item_status(
    request: Request,
    item_id: str | None = Query(None, alias="itemId"),
    article_number: str | None = Query(None, alias="articleNumber"),
    sku: str | None = Query(None),
    session: AsyncSession = Depends(get_db),
):
    return await _respond(
        get_photography_item_status,
        request,
        session,
        itemId=item_id,
        articleNumber=article_number,
        sku=sku,
    )
