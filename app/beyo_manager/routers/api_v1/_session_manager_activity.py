"""Human activity for the Session Manager routes: keeping production awake while a
photographer works.

Production stops when nobody has *used* it for a while (`services/infra/activity/
human_activity.py`). These routes are key-authenticated, never pass through
`get_jwt_claims`, and so are invisible to `ActivityMiddleware`; like the pricing route,
they record their own events, under the `session_manager` scope.

The rule is the platform's own (`counts_as_human`): a request marked
`X-Beyo-Activity: user` counts; an unmarked write (PUT/POST) counts; an unmarked read
(GET) or anything marked `background` does not. On top of that:

* only answers given after the key was accepted, and meaning something was done or
  looked up: 200, 404, 409. A 401, a 422 (a malformed request) or a 500 never counts;
* the activity PUT counts only on a 200 that leaves Manager recording, or just changed
  what it records: a heartbeat answered `ended` means nothing is being recorded, so it
  must not hold production awake. This is what lets a running session's heartbeats keep
  production awake, and nothing else.

Handoff: docs/handoff/to_session_manager/SESSION_MANAGER_WAKE_AND_ACTIVITY_v1_20261211.md.
"""

from __future__ import annotations

from fastapi import Request
from starlette.background import BackgroundTask
from starlette.responses import Response

from beyo_manager.services.infra.activity.human_activity import (
    ACTIVITY_HEADER,
    SOURCE_HTTP,
    counts_as_human,
    record_human_activity,
)

SESSION_MANAGER_ACTIVITY_SCOPE = "session_manager"
_COUNTED_STATUSES = frozenset({200, 404, 409})
# The one activity answer that means "Manager is recording nothing for this worker".
_NOT_RECORDING = "ended"


def record_session_manager_activity(request: Request, response: Response) -> Response:
    """Attach the activity write to `response` when the request counts. Returns it.

    Recorded after the response is sent; the recorder is throttled and never raises."""
    if response.status_code in _COUNTED_STATUSES and counts_as_human(
        request.method, request.headers.get(ACTIVITY_HEADER)
    ):
        response.background = BackgroundTask(
            record_human_activity, app_scope=SESSION_MANAGER_ACTIVITY_SCOPE, source=SOURCE_HTTP
        )
    return response


def activity_put_counts(outcome) -> bool:
    """Whether an activity PUT's outcome may count: a success that is not `ended`."""
    if not outcome.success:
        return False
    data = outcome.data if isinstance(outcome.data, dict) else {}
    return data.get("applied") != _NOT_RECORDING
