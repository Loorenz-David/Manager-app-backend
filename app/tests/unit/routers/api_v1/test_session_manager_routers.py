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
