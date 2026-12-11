"""Inbound API-key check for Session Manager (the photography app).

Session Manager has its own key (`MANAGER_API_KEY_TO_SESSION_MANAGER_APP`) in the same
`X-API-KEY` header the other internal apps use, and its own workspace setting
(`SESSION_MANAGER_WORKSPACE_ID`) — owner decisions D4 and D13. The check mirrors
`pricing_api/auth.py` but logs under its own event type.

Contract: docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md §3.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Mapping
from dataclasses import replace

from sqlalchemy import text

from beyo_manager.config import settings
from beyo_manager.errors.permissions import SessionManagerAuthError
from beyo_manager.services.context import ServiceContext

logger = logging.getLogger(__name__)


def refuse_session_manager_auth(cause: str) -> SessionManagerAuthError:
    """One 401 body for every cause. The cause goes to the log only; the key is never
    logged, only whether it matched."""
    logger.warning(
        "session manager auth refused | cause=%s",
        cause,
        extra={
            "event_type": "session_manager.auth_refused",
            "cause": cause,
            "status_code": 401,
        },
    )
    return SessionManagerAuthError()


def verify_session_manager_request(headers: Mapping[str, str]) -> str:
    """Return the configured workspace id, or raise the identical 401.

    The caller still has to confirm the workspace row exists (`workspace_not_found`),
    because that needs the session — `authenticate_session_manager` does both.
    """
    api_key = settings.manager_api_key_to_session_manager_app
    workspace_id = settings.session_manager_workspace_id
    if api_key is None or not api_key.strip():
        raise refuse_session_manager_auth("server_api_key_not_configured")
    if workspace_id is None or not workspace_id.strip():
        raise refuse_session_manager_auth("server_workspace_id_not_configured")

    provided = headers.get("x-api-key")
    if provided is None:
        raise refuse_session_manager_auth("missing_x_api_key_header")

    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str, which would
    # surface as a 500 instead of a 401.
    if not hmac.compare_digest(provided.encode("utf-8"), api_key.encode("utf-8")):
        raise refuse_session_manager_auth("x_api_key_mismatch")

    return workspace_id


async def authenticate_session_manager(ctx: ServiceContext) -> ServiceContext:
    """Authenticate the request and return a context scoped to the configured workspace.

    `ctx.incoming_data["headers"]` carries the request headers; the returned context
    carries the rest of `incoming_data` without them. Runs inside `run_service`, so a
    refusal renders like any other `DomainError`.
    """
    incoming = dict(ctx.incoming_data)
    workspace_id = verify_session_manager_request(incoming.pop("headers", None) or {})
    exists = (
        await ctx.session.execute(
            text("SELECT 1 FROM workspaces WHERE client_id = :ws"),
            {"ws": workspace_id},
        )
    ).first()
    if exists is None:
        raise refuse_session_manager_auth("workspace_not_found")
    return replace(ctx, identity={"workspace_id": workspace_id}, incoming_data=incoming)
