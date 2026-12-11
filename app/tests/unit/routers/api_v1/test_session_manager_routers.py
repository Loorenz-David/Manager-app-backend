"""Session Manager routers (`/api/v1/session-manager`, `/api/v1/photography`): forwarding and the 401 shape.

Contract: docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md §2–§5.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from beyo_manager.config import settings
from beyo_manager.models.database import get_db
from beyo_manager.routers.api_v1 import photography_activity, session_manager_items

pytestmark = pytest.mark.unit


class _StubSession:
    """No database: the key check refuses before any query. Reports an open transaction so
    a command's `maybe_begin` joins instead of trying to begin one."""

    def in_transaction(self) -> bool:
        return True


def _client(monkeypatch, run_service_result=None):
    app = FastAPI()
    app.include_router(session_manager_items.router, prefix="/api/v1/session-manager")
    app.include_router(photography_activity.router, prefix="/api/v1/photography")
    captured: dict = {}

    async def _fake_get_db():
        yield _StubSession()

    app.dependency_overrides[get_db] = _fake_get_db
    if run_service_result is not None:
        async def _fake_run_service(command, ctx):
            captured["command"] = command.__name__
            captured["incoming_data"] = ctx.incoming_data
            captured["identity"] = ctx.identity
            return run_service_result

        monkeypatch.setattr(session_manager_items, "run_service", _fake_run_service)
        monkeypatch.setattr(photography_activity, "run_service", _fake_run_service)
    return TestClient(app), captured


def _forwarded(captured: dict) -> dict:
    return {k: v for k, v in captured["incoming_data"].items() if k != "headers"}


@pytest.mark.parametrize(
    ("path", "params", "command", "expected"),
    [
        ("/api/v1/session-manager/items/search", {"articleNumber": "A-1"}, "search_items_for_session_manager",
         {"sku": None, "articleNumber": "A-1", "q": None}),
        ("/api/v1/session-manager/items/search", {"sku": "S-1", "q": "Q-1"}, "search_items_for_session_manager",
         {"sku": "S-1", "articleNumber": None, "q": "Q-1"}),
        ("/api/v1/photography/workers", {}, "list_photographers", {}),
        ("/api/v1/photography/pause-reasons", {"workerId": "usr_1"}, "list_photography_pause_reasons",
         {"worker_id": "usr_1"}),
        ("/api/v1/photography/items/status", {"itemId": "itm_1", "articleNumber": "A-1", "sku": "S-1"},
         "get_photography_item_status", {"itemId": "itm_1", "articleNumber": "A-1", "sku": "S-1"}),
    ],
    ids=["search-article", "search-two-params", "workers", "pause-reasons", "status"],
)
def test_routes_forward_their_aliased_params_and_the_key_header(monkeypatch, path, params, command, expected):
    data = {"anything": 1}
    client, captured = _client(monkeypatch, SimpleNamespace(success=True, data=data, error=None))

    response = client.get(path, params=params, headers={"X-API-KEY": "k"})

    assert response.status_code == 200
    assert response.json() == {"data": data, "ok": True, "warnings": []}
    assert captured["command"] == command
    assert captured["identity"] == {}
    assert _forwarded(captured) == expected
    assert captured["incoming_data"]["headers"]["x-api-key"] == "k"


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/session-manager/items/search?sku=ABC-1",
        "/api/v1/photography/workers",
        "/api/v1/photography/pause-reasons",
        "/api/v1/photography/items/status?sku=ABC-1",
    ],
)
def test_every_401_cause_renders_the_same_body(monkeypatch, path):
    # Real run_service: the key check refuses before any database access.
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", "k")
    monkeypatch.setattr(settings, "session_manager_workspace_id", "ws_configured")
    monkeypatch.setattr(settings, "manager_api_key_to_location_tracker_app", "scanner")
    client, _ = _client(monkeypatch)

    missing = client.get(path)
    wrong = client.get(path, headers={"X-API-KEY": "nope"})
    scanner = client.get(path, headers={"X-API-KEY": "scanner"})

    assert missing.status_code == wrong.status_code == scanner.status_code == 401
    assert missing.json() == wrong.json() == scanner.json() == {"error": "Unauthorized.", "ok": False}


def test_an_unset_key_refuses_even_an_empty_header(monkeypatch):
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", None)
    monkeypatch.setattr(settings, "session_manager_workspace_id", "ws_configured")
    client, _ = _client(monkeypatch)

    response = client.get("/api/v1/photography/workers", headers={"X-API-KEY": ""})

    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized.", "ok": False}


def test_put_activity_forwards_the_worker_and_the_raw_body(monkeypatch):
    client, captured = _client(monkeypatch, SimpleNamespace(success=True, data={"applied": "started"}, error=None))
    body = {"instanceId": "sm-a", "sequence": 3, "intent": "set", "activity": None}

    response = client.put("/api/v1/photography/workers/usr_1/activity", json=body, headers={"X-API-KEY": "k"})

    assert response.status_code == 200
    assert captured["command"] == "set_worker_activity"
    assert _forwarded(captured) == {"worker_id": "usr_1", "body": body}


def test_put_activity_hands_malformed_json_to_the_service_as_none(monkeypatch):
    client, captured = _client(monkeypatch, SimpleNamespace(success=True, data={}, error=None))

    client.put(
        "/api/v1/photography/workers/usr_1/activity",
        content=b"{not json",
        headers={"X-API-KEY": "k", "Content-Type": "application/json"},
    )

    assert _forwarded(captured) == {"worker_id": "usr_1", "body": None}


def test_get_activity_forwards_the_worker(monkeypatch):
    client, captured = _client(monkeypatch, SimpleNamespace(success=True, data={"activity": {}}, error=None))

    client.get("/api/v1/photography/workers/usr_9/activity", headers={"X-API-KEY": "k"})

    assert (captured["command"], _forwarded(captured)) == ("get_worker_activity", {"worker_id": "usr_9"})


@pytest.mark.parametrize("method", ["put", "get"])
def test_activity_routes_refuse_a_wrong_key_with_the_same_401(monkeypatch, method):
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", "k")
    monkeypatch.setattr(settings, "session_manager_workspace_id", "ws_configured")
    client, _ = _client(monkeypatch)

    response = getattr(client, method)("/api/v1/photography/workers/usr_1/activity", headers={"X-API-KEY": "nope"})

    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized.", "ok": False}


@pytest.mark.parametrize(
    "path, command",
    [
        ("/api/v1/photography/items/complete", "complete_photography"),
        ("/api/v1/photography/items/mark-time-inaccurate", "mark_photography_time_inaccurate"),
    ],
)
def test_item_posts_forward_the_raw_body_and_none_for_malformed_json(monkeypatch, path, command):
    client, captured = _client(monkeypatch, SimpleNamespace(success=True, data={"result": "marked"}, error=None))
    body = {"workerId": "usr_1", "item": {"sku": "S-1"}, "markTimeInaccurate": True}

    response = client.post(path, json=body, headers={"X-API-KEY": "k"})
    assert response.status_code == 200
    assert (captured["command"], _forwarded(captured)) == (command, {"body": body})

    client.post(path, content=b"{not json", headers={"X-API-KEY": "k", "Content-Type": "application/json"})
    assert _forwarded(captured) == {"body": None}


@pytest.mark.parametrize(
    "path", ["/api/v1/photography/items/complete", "/api/v1/photography/items/mark-time-inaccurate"]
)
def test_item_posts_refuse_a_wrong_key_with_the_same_401(monkeypatch, path):
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", "k")
    monkeypatch.setattr(settings, "session_manager_workspace_id", "ws_configured")
    client, _ = _client(monkeypatch)

    response = client.post(path, content=b"{not json", headers={"X-API-KEY": "nope"})

    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized.", "ok": False}


# --- activity: a photographer's work keeps production awake ---------------------------------------------------
# Handoff: docs/handoff/to_session_manager/SESSION_MANAGER_WAKE_AND_ACTIVITY_v1_20261211.md.

from beyo_manager.routers.api_v1 import _session_manager_activity  # noqa: E402

_EVENT = [{"app_scope": "session_manager", "source": "http"}]
_ACTIVITY = "/api/v1/photography/workers/usr_1/activity"
_ACTIVITY_BODY = {"instanceId": "sm-a", "sequence": 4, "intent": "heartbeat", "activity": None}


def _recording(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def _record(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(_session_manager_activity, "record_human_activity", _record)
    return calls


def _refusal(status: int):
    from beyo_manager.errors.base import DomainError

    class _Refusal(DomainError):
        http_status = status

    return SimpleNamespace(success=False, data=None, error=_Refusal("refused"))


def _ok(data=None):
    return SimpleNamespace(success=True, data=data if data is not None else {"anything": 1}, error=None)


_READS = [
    "/api/v1/session-manager/items/search?q=T3-2",
    "/api/v1/photography/workers",
    "/api/v1/photography/pause-reasons",
    "/api/v1/photography/items/status?sku=S-1",
    _ACTIVITY,
]


@pytest.mark.parametrize("path", _READS)
@pytest.mark.parametrize("result", [_ok(), _refusal(404), _refusal(409)], ids=["ok", "404", "409"])
def test_a_user_marked_read_records_session_manager_activity(monkeypatch, path, result):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, result)

    client.get(path, headers={"X-API-KEY": "k", "X-Beyo-Activity": "user"})

    assert calls == _EVENT


@pytest.mark.parametrize("path", _READS)
@pytest.mark.parametrize("marker", [None, "background", "something-else"], ids=["unmarked", "background", "unknown"])
def test_an_unmarked_or_background_read_records_nothing(monkeypatch, path, marker):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, _ok())
    headers = {"X-API-KEY": "k"} | ({"X-Beyo-Activity": marker} if marker else {})

    response = client.get(path, headers=headers)

    assert response.status_code == 200
    assert calls == []


@pytest.mark.parametrize("applied", ["started", "resumed", "switched", "paused", "unchanged", "stale_ignored"])
@pytest.mark.parametrize("marker", [None, "user"], ids=["unmarked", "user"])
def test_an_activity_put_that_leaves_manager_recording_records_activity(monkeypatch, applied, marker):
    # Heartbeats included: a running session keeps production awake.
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, _ok({"applied": applied}))
    headers = {"X-API-KEY": "k"} | ({"X-Beyo-Activity": marker} if marker else {})

    client.put(_ACTIVITY, json=_ACTIVITY_BODY, headers=headers)

    assert calls == _EVENT


@pytest.mark.parametrize(
    "result",
    [_ok({"applied": "ended"}), _refusal(404), _refusal(409), _refusal(422), _refusal(500)],
    ids=["ended", "404", "409-superseded", "422", "500"],
)
def test_an_activity_put_that_records_nothing_never_keeps_production_awake(monkeypatch, result):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, result)

    client.put(_ACTIVITY, json=_ACTIVITY_BODY, headers={"X-API-KEY": "k", "X-Beyo-Activity": "user"})

    assert calls == []


def test_a_background_activity_put_records_nothing(monkeypatch):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, _ok({"applied": "unchanged"}))

    client.put(_ACTIVITY, json=_ACTIVITY_BODY, headers={"X-API-KEY": "k", "X-Beyo-Activity": "background"})

    assert calls == []


_POSTS = ["/api/v1/photography/items/complete", "/api/v1/photography/items/mark-time-inaccurate"]


@pytest.mark.parametrize("path", _POSTS)
@pytest.mark.parametrize("marker", [None, "user"], ids=["unmarked", "user"])
@pytest.mark.parametrize("result", [_ok({"result": "completed"}), _refusal(409)], ids=["ok", "409"])
def test_an_item_post_records_activity_unless_marked_background(monkeypatch, path, marker, result):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, result)
    headers = {"X-API-KEY": "k"} | ({"X-Beyo-Activity": marker} if marker else {})

    client.post(path, json={"workerId": "usr_1"}, headers=headers)

    assert calls == _EVENT


@pytest.mark.parametrize("path", _POSTS)
def test_an_outbox_delivery_marked_background_records_nothing(monkeypatch, path):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, _ok({"result": "already_completed"}))

    client.post(path, json={"workerId": "usr_1"}, headers={"X-API-KEY": "k", "X-Beyo-Activity": "background"})

    assert calls == []


@pytest.mark.parametrize(
    "method, path",
    [("get", "/api/v1/session-manager/items/search?sku=ABC-1"), ("get", "/api/v1/photography/workers"),
     ("put", _ACTIVITY), ("post", _POSTS[0])],
)
def test_a_refused_key_records_nothing(monkeypatch, method, path):
    monkeypatch.setattr(settings, "manager_api_key_to_session_manager_app", "k")
    monkeypatch.setattr(settings, "session_manager_workspace_id", "ws_configured")
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch)
    kwargs = {"json": _ACTIVITY_BODY} if method != "get" else {}

    response = getattr(client, method)(path, headers={"X-API-KEY": "nope", "X-Beyo-Activity": "user"}, **kwargs)

    assert response.status_code == 401
    assert calls == []


def test_a_malformed_search_records_nothing(monkeypatch):
    calls = _recording(monkeypatch)
    client, _ = _client(monkeypatch, _refusal(422))

    client.get("/api/v1/session-manager/items/search?q=T3", headers={"X-API-KEY": "k", "X-Beyo-Activity": "user"})

    assert calls == []
