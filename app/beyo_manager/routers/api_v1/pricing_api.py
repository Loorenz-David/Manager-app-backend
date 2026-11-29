"""Router: /api/v1/pricing (inbound, for the external pricing app).

Key-authenticated by `X-API-KEY` (the Scanner's shared inbound key — see
`services/infra/pricing_api/auth.py`), not by JWT. Read-only.

Activity: a lookup the pricing app marks `X-Beyo-Activity: user` (a person asked for
it) is a human event under the `pricing` scope, so production does not go to sleep
while someone is pricing. These requests never pass through `get_jwt_claims`, so
`ActivityMiddleware` cannot see them; the route records them itself. Unmarked or
`background` requests (a health check, anything automatic) never count — the same
rule `counts_as_human` applies to every GET.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from beyo_manager.models.database import get_db
from beyo_manager.routers.http.response import build_err, build_ok
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.infra.activity.human_activity import (
    ACTIVITY_HEADER,
    SOURCE_HTTP,
    counts_as_human,
    record_human_activity,
)
from beyo_manager.services.queries.item_economics.get_item_costs_by_sku import (
    get_item_costs_for_pricing_app,
)
from beyo_manager.services.run_service import run_service

router = APIRouter()

PRICING_ACTIVITY_SCOPE = "pricing"
_COUNTED_STATUSES = frozenset({200, 404, 409})


@router.get("/item-costs")
async def route_get_item_costs(
    request: Request,
    sku: str = Query(..., min_length=1, max_length=128),
    session: AsyncSession = Depends(get_db),
):
    ctx = ServiceContext(
        identity={},
        incoming_data={"headers": request.headers, "sku": sku},
        session=session,
    )
    outcome = await run_service(get_item_costs_for_pricing_app, ctx)
    response = build_err(outcome.error) if not outcome.success else build_ok(outcome.data)

    # Only answers given after the key and workspace were accepted: 200, or a 404/409
    # (still a person looking an item up). A 401 or an unexpected 500 never counts.
    # Recorded after the response is sent; the recorder never raises.
    if response.status_code in _COUNTED_STATUSES and counts_as_human(
        request.method, request.headers.get(ACTIVITY_HEADER)
    ):
        response.background = BackgroundTask(
            record_human_activity, app_scope=PRICING_ACTIVITY_SCOPE, source=SOURCE_HTTP
        )
    return response
