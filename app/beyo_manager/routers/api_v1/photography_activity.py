"""Router: /api/v1/photography (inbound, for Session Manager — permanent).

The photographer-activity surface: Session Manager tells Manager what a photographer is
working on, and Manager records it through its existing step and time services (owner
decision D15: wrap, never reimplement). Key-authenticated by `X-API-KEY`
(`services/infra/session_manager/auth.py`), not by JWT. Query parameters are validated by
the services, so every refusal renders in the house envelope (contract v2 §2).
Every route records human activity when the request counts, so production stays awake
while a photographer works (`_session_manager_activity`).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from beyo_manager.models.database import get_db
from beyo_manager.routers.api_v1._session_manager_activity import (
    activity_put_counts,
    record_session_manager_activity,
)
from beyo_manager.routers.http.response import build_err, build_ok
from beyo_manager.services.context import ServiceContext
from beyo_manager.services.commands.photography_activity.complete_photography import (
    complete_photography,
)
from beyo_manager.services.commands.photography_activity.mark_photography_time_inaccurate import (
    mark_photography_time_inaccurate,
)
from beyo_manager.services.commands.photography_activity.set_worker_activity import (
    set_worker_activity,
)
from beyo_manager.services.queries.photography_activity.get_worker_activity import (
    get_worker_activity,
)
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


async def _outcome(command, request: Request, session: AsyncSession, **incoming):
    ctx = ServiceContext(
        identity={},
        incoming_data={"headers": request.headers, **incoming},
        session=session,
    )
    return await run_service(command, ctx)


def _render(outcome):
    return build_err(outcome.error) if not outcome.success else build_ok(outcome.data)


async def _respond(command, request: Request, session: AsyncSession, **incoming):
    """Run the command and render it; record human activity when the request counts
    (`_session_manager_activity`)."""
    outcome = await _outcome(command, request, session, **incoming)
    return record_session_manager_activity(request, _render(outcome))


async def _json_body(request: Request):
    """The raw JSON body, or None when it does not parse. The services authenticate
    *before* parsing it, so a malformed body from an unauthenticated caller still gets the
    identical 401."""
    try:
        return await request.json()
    except ValueError:
        return None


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


@router.put("/workers/{worker_id}/activity")
async def route_set_worker_activity(
    worker_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db),
):
    outcome = await _outcome(
        set_worker_activity, request, session, worker_id=worker_id, body=await _json_body(request)
    )
    response = _render(outcome)
    # A heartbeat answered `ended` (Manager records nothing) never keeps production awake.
    return record_session_manager_activity(request, response) if activity_put_counts(outcome) else response


@router.get("/workers/{worker_id}/activity")
async def route_get_worker_activity(
    worker_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db),
):
    return await _respond(get_worker_activity, request, session, worker_id=worker_id)


@router.post("/items/complete")
async def route_complete_photography(request: Request, session: AsyncSession = Depends(get_db)):
    return await _respond(complete_photography, request, session, body=await _json_body(request))


@router.post("/items/mark-time-inaccurate")
async def route_mark_photography_time_inaccurate(request: Request, session: AsyncSession = Depends(get_db)):
    return await _respond(mark_photography_time_inaccurate, request, session, body=await _json_body(request))
