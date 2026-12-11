"""Router: /api/v1/session-manager (inbound, for Session Manager — TRANSITIONAL).

Item discovery until Central Domain supplies items; delete this router, its package
(`services/queries/session_manager/`) and its `register_v1_routers` line together.
Key-authenticated by `X-API-KEY` (`services/infra/session_manager/auth.py`), not by JWT.
Query parameters are validated by the service, so every refusal renders in the house
envelope with a machine-readable code (contract v2 §2).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.models.database import get_db
from beyo_manager.routers.api_v1._session_manager_activity import record_session_manager_activity
from beyo_manager.routers.http.response import build_err, build_ok
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.queries.session_manager.search_items import (
    search_items_for_session_manager,
)
from beyo_manager.services.run_service import run_service

router = APIRouter()


@router.get("/items/search")
async def route_search_items(
    request: Request,
    sku: str | None = Query(None),
    article_number: str | None = Query(None, alias="articleNumber"),
    q: str | None = Query(None),
    session: AsyncSession = Depends(get_db),
):
    ctx = ServiceContext(
        identity={},
        incoming_data={"headers": request.headers, "sku": sku, "articleNumber": article_number, "q": q},
        session=session,
    )
    outcome = await run_service(search_items_for_session_manager, ctx)
    response = build_err(outcome.error) if not outcome.success else build_ok(outcome.data)
    # A search the photographer typed (`X-Beyo-Activity: user`) keeps production awake.
    return record_session_manager_activity(request, response)
